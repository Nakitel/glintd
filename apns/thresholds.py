"""Threshold engine. Runs each scheduler tick after collectors
have written. Pulls the latest hot row for relevant metrics,
compares against per-event thresholds, and fires through the
relay when state crosses (rising-edge - fire once on entry, not
every tick while bad).

Events:

    wan.lost            - no default route on the router for two
                          checks in a row
    wan.recovered       - a default route is back after wan.lost
    wan.failover_up     - moved to a better uplink (e.g. ethernet
                          plugged in, was on cellular)
    wan.failover_down   - moved to a lesser uplink (e.g. ethernet
                          unplugged, falling back to cellular)
    battery.low         - on battery, below 20 %
    battery.critical    - on battery, below 10 %
    battery.unplugged   - `battery.charging` flipped 1 → 0 with pct < 95
    battery.charging    - flipped 0 → 1
    sim.switched        - active SIM slot changed
    sim.data_80 / _100  - a SIM reached 80 / 100 % of the data limit
                          set in the router's web admin
    vpn.down            - a WireGuard tunnel of the router's own sends,
                          and its server has not answered for 4 min
    vpn.up              - it answers again after vpn.down
    client.new          - a device never seen before joined
    pings.all_dead      - there is a route, but no pinged host has
                          answered for 90 s
    pings.recovered     - a host answers again after pings.all_dead
    sms.received        - one for each SMS
    router.booted       - the daemon is up within 5 min of the kernel

Every event is also written to the journal (`get_events`), whether
or not a phone is registered or the push was muted. SMS are not:
their text belongs in Messages only.

An alert that could not leave the router waits for the next time the
relay is reached, up to RETRY_FOR_S. A lost uplink is when most alerts
happen, and exactly when none of them can be sent.

State across ticks is in-memory so we fire on transitions only.
Persistence isn't required - restart just resets edge detection, worst
case the user gets a re-fire of an active alert which is harmless.
"""
from __future__ import annotations
import json
import os
import subprocess
import time
from glintd.apns import recipients
from glintd.apns.liveactivity import LiveActivityUpdater, friendly_model
from glintd.apns.relay_client import push, router_id
from glintd.collectors import signal, tunnels, uplink


# The kinds of uplink, best first: what to call them in an alert.
_UPLINKS = {
    "ethernet":  "ethernet",
    "wifi":      "Wi-Fi",
    "tethering": "tethering",
    "cellular":  "cellular",
}


# Per-event default minimum interval between identical fires
# (seconds). Even if the threshold flaps, we won't push the same
# event twice within this window. Keeps the user's notification
# tray quiet during bad-network thrashing.
COOLDOWN_S = {
    "wan.lost":           300,
    "wan.failover_up":    60,
    "wan.failover_down":  60,
    "battery.low":        1800,
    "battery.critical":   600,
    "battery.unplugged":  600,
    "battery.charging":   600,
    "sim.switched":       60,
    "pings.all_dead":     300,
    # The end of an outage is told when its beginning was; see `_end`.
    "wan.recovered":      0,
    "pings.recovered":    0,
    # Their own state decides when they repeat; see _evaluate_quota,
    # _evaluate_clients, _evaluate_tunnels and _evaluate_sms.
    "sim.data_80":        0,
    "sim.data_100":       0,
    "client.new":         0,
    "vpn.up":             0,
    "vpn.down":           0,
    "sms.received":       0,
}

# How long an alert that could not be sent is worth sending, and how
# many of them are kept.
RETRY_FOR_S = 900
RETRY_KEEP = 30     # one event is up to three, for iPhone, Mac and Android

# An end that makes the news of the beginning pointless when both reach
# the phone together.
_ENDS = {"wan.recovered": "wan.lost", "pings.recovered": "pings.all_dead",
         "vpn.up": "vpn.down"}

# WireGuard renews its handshake every 2 min while there is traffic, and
# gives up on a server that is silent for 3.
TUNNEL_UP_S = 180
TUNNEL_DOWN_S = 240

# More SMS than this at once are one alert with their number.
SMS_AT_ONCE = 5

# Strangers cause these alerts, by sending SMS or by joining the Wi-Fi
# under one address after another. For each of the two events, so many in
# a row and one more every so many seconds. Any above that wait and are
# told as a number, so that they do not use up what the relay accepts
# from a router and take the place of the other alerts.
STRANGERS_AT_ONCE = 20
STRANGERS_EVERY_S = 180


# How often the SIM counters are compared with their limits.
QUOTA_EVERY_S = 300

# No answer from any pinged host for this long counts as an outage:
# three rounds of the pings collector.
PING_SILENCE_S = 90


class ThresholdEngine:
    """Holds last-fire timestamps + last-known state per metric
    so transitions can be detected. Single instance per daemon."""

    def __init__(self):
        # event_id → unix-seconds of last fire
        self.last_fire: dict[str, int] = {}
        self._charging: bool | None = None
        # 0 fine, 1 low, 2 critical
        self._battery_level = 0
        # The most charge since the charger was connected.
        self._charged_to = 0
        self._sim: int | None = None
        self._uplink: str | None = None
        # SMS filenames of this check and of the one before. None until
        # the first check: the existing inbox is not news.
        self._sms: set[str] | None = None
        self._sms_before: set[str] = set()
        # {event: (alerts left, as of)}, see _room
        self._allowance: dict[str, tuple[float, int]] = {}
        # {event: how many have not been told yet}
        self._untold = {"sms.received": 0, "client.new": 0}
        # Stashed during evaluate() so `_fire` can write the journal and
        # prune rejected tokens. The daemon's main loop is
        # single-threaded.
        self._store = None
        self._boot_checked = False
        # When the current outage began, None while all is well.
        self._route_lost_at: int | None = None
        self._internet_lost_at: int | None = None
        # Consecutive checks without a default route.
        self._routeless = 0
        # Since when the pings have had a route to answer over. Keeps
        # samples from before an outage or a restart from reading as
        # silence.
        self._online_since: int | None = None
        # {interface: {"since", "tx", "sent_at", "silent", "down"}}
        self._tunnels: dict[str, dict] = {}
        self._quota_due = 0
        # Slots whose counter just fell; see _evaluate_quota.
        self._quota_fell: set[int] = set()
        # Events whose last fire passed the cooldown, by their key (see
        # `_fire`); see `_end`.
        self._told: set[str] = set()
        # Alerts for the next time the relay is reached. After a failure
        # new ones do not try again at once: every try holds the
        # collectors up.
        self._waiting: list[dict] = []
        self._no_try_before = 0.0

    @property
    def has_waiting(self) -> bool:
        return bool(self._waiting)

    def clock_moved(self, step: int, now: int) -> None:
        """The router's clock was wrong and has just been set."""
        self.last_fire = {e: t + step for e, t in self.last_fire.items()}
        for name in ("_route_lost_at", "_internet_lost_at"):
            if getattr(self, name) is not None:
                setattr(self, name, getattr(self, name) + step)
        for alert in self._waiting:
            alert["until"] += step
        # Pings and handshakes carry the old time until the next one.
        if self._online_since is not None:
            self._online_since = now
        for t in self._tunnels.values():
            t["since"], t["sent_at"] = now, 0
        self._quota_due = 0

    def evaluate(self, store, caps, tokens: list[dict]) -> None:
        """One pass. `store` is the daemon's Store; `tokens` is
        `recipients.phones()`. Returns nothing - side effects only
        (journal, push, state update). Runs with no tokens as well: the
        journal has to have the events that happened before anyone
        looked."""
        self._store = store
        now = int(time.time())
        self._evaluate_boot(tokens, now)
        if caps.has_battery or caps.has_mcu:
            self._evaluate_battery(store, caps, tokens, now)
        if caps.has_modem:
            self._evaluate_sim(tokens, now)
        online = self._evaluate_uplink(tokens, now)
        if online:
            self._evaluate_pings(store, tokens, now)
        if online and caps.has_wireguard and self._internet_lost_at is None:
            self._evaluate_tunnels(tokens, now)
        if caps.has_modem:
            self._evaluate_quota(store, tokens, now)
        self._evaluate_clients(store, tokens, now)
        if caps.has_modem:
            self._evaluate_sms(tokens, now)

    def _evaluate_boot(self, tokens: list[dict], now: int) -> None:
        """Once per start of the daemon. `glintd restart` on a router
        that has been up for longer is not a boot."""
        if self._boot_checked:
            return
        self._boot_checked = True
        uptime = _router_uptime()
        if uptime is not None and uptime < 300:
            self._fire("router.booted", tokens, now,
                       title="Router started",
                       body="Glint companion is back online.")

    def _evaluate_battery(self, store, caps, tokens: list[dict],
                          now: int) -> None:
        def reading(metric: str) -> float | None:
            row = store.conn.execute(
                "SELECT value FROM samples_hot WHERE metric = ? "
                "AND ts > ? ORDER BY ts DESC LIMIT 1",
                (metric, now - 300)).fetchone()
            return row["value"] if row else None

        level_now, plugged = reading("battery.pct"), reading("battery.charging")
        pct = None if level_now is None else int(level_now)
        name = friendly_model(caps.model)
        before = self._charging
        if plugged is not None:
            self._charging = plugged > 0.5
        unplugged = before is True and self._charging is False
        if unplugged:
            if pct is None or pct < 95:
                left = "." if pct is None else f", {pct}% left."
                self._fire("battery.unplugged", tokens, now,
                           title=f"{name} unplugged",
                           body=f"Running on battery{left}")
        elif before is False and self._charging is True:
            at = "." if pct is None else f" at {pct}%."
            self._fire("battery.charging", tokens, now,
                       title=f"{name} charging",
                       body=f"Power restored{at}")
        if pct is None:
            return
        self._charged_to = max(self._charged_to, pct) if self._charging else 0
        level = 2 if pct < 10 else 1 if pct < 20 else 0
        if level <= self._battery_level:
            self._battery_level = level
            return
        # No warning at 15 % while it charges. But a weak port may give
        # less than the router needs.
        if self._charging and pct > self._charged_to - 2:
            return
        self._battery_level = level
        if unplugged:
            # Who heard of that has just read how much is left.
            tokens = [t for t in tokens
                      if "battery.unplugged" in t["disabled_events"]]
        if level == 2:
            self._fire("battery.critical", tokens, now,
                       title=f"{name} battery critical",
                       body=f"{pct}% - find a charger.")
        else:
            self._fire("battery.low", tokens, now,
                       title=f"{name} battery low",
                       body=f"{pct}% remaining.")

    def _evaluate_sim(self, tokens: list[dict], now: int) -> None:
        active = signal.online_slot()
        if active is None:
            return
        slot, carrier = active
        before, self._sim = self._sim, slot
        if before is not None and before != slot:
            named = f"SIM {slot} ({carrier})" if carrier else f"SIM {slot}"
            self._fire("sim.switched", tokens, now,
                       title="SIM switched",
                       body=f"Cellular switched to {named}.")

    def _evaluate_uplink(self, tokens: list[dict], now: int) -> bool:
        """Follow the kernel's default route: which kind of uplink
        carries it, and whether there is one at all. Link state of
        the ethernet port alone says neither - unplugging the cable
        on a router that falls back to its SIM is not an outage.
        Returns whether the router has an uplink."""
        dev = uplink.default_route_dev()
        if dev is None:
            return self._route_lost_at is None  # could not tell
        if not dev:
            self._routeless += 1
            self._online_since = None
            # The route is gone for a moment during every failover;
            # only the second miss in a row is an outage.
            if (self._routeless == 2 and self._uplink is not None
                    and self._route_lost_at is None):
                self._route_lost_at = now
                # One outage, one pair of events.
                self._internet_lost_at = None
                self._withdraw("pings.all_dead")
                self._fire("wan.lost", tokens, now,
                           title="WAN dropped",
                           body="No upstream link on the router.")
            return False
        self._routeless = 0
        if self._online_since is None:
            self._online_since = now
        # "" for a VPN tunnel, which goes over the link there was.
        before = self._uplink
        self._uplink = kind = uplink.kind(dev) or before or ""
        if self._route_lost_at is not None:
            gone = _duration(now - self._route_lost_at)
            self._route_lost_at = None
            via = f" via {_UPLINKS[kind]}" if kind else ""
            self._end("wan.recovered", tokens, now,
                      title="WAN restored",
                      body=f"Back online{via} after {gone}.")
        elif before and before != kind:
            better = (list(_UPLINKS).index(kind)
                      < list(_UPLINKS).index(before))
            if better:
                self._fire("wan.failover_up", tokens, now,
                           title="WAN upgraded",
                           body=f"Switched to {_UPLINKS[kind]} "
                                f"(was {_UPLINKS[before]}).")
            else:
                self._fire("wan.failover_down", tokens, now,
                           title="WAN failover",
                           body=f"Fell back to {_UPLINKS[kind]} "
                                f"(was {_UPLINKS[before]}).")
        return True

    def _evaluate_pings(self, store, tokens: list[dict],
                        now: int) -> None:
        """Internet reachability. Checks for the *absence* of recent
        samples, since a failed ping writes none. Any `pings.*` host
        counts, so a custom host list works too."""
        row = store.conn.execute(
            "SELECT MAX(ts) AS ts FROM samples_hot "
            "WHERE metric GLOB 'pings.*'").fetchone()
        last = row["ts"] if row is not None else None
        if last is None:
            # Nothing ever answered in the past hour: more likely a
            # network that drops pings than an outage that began now.
            return
        if now - last <= PING_SILENCE_S:
            if self._internet_lost_at is not None:
                gone = _duration(now - self._internet_lost_at)
                self._internet_lost_at = None
                self._online_since = now    # for the tunnels
                self._end("pings.recovered", tokens, now,
                          title="Internet is back",
                          body=f"It was unreachable for {gone}.")
            return
        if now - (self._online_since or now) <= PING_SILENCE_S:
            return
        if self._internet_lost_at is None:
            self._internet_lost_at = last
            self._fire("pings.all_dead", tokens, now,
                       title="No internet on the router",
                       body="Every pinged host is unreachable.")

    def _evaluate_tunnels(self, tokens: list[dict], now: int) -> None:
        """The router's own WireGuard tunnels. An old handshake alone
        does not mean much: a tunnel nobody uses has one too. It is down
        when the router keeps sending into it and gets no handshake.
        A tunnel that was switched off is not in the list: whoever did
        that knows."""
        peers = tunnels.peers()
        if peers is None:
            return
        found: dict[str, tuple[int, int]] = {}
        for p in peers:
            # Without an address it waits for others to connect, as the
            # router's own VPN server does for phones that come and go.
            if p["endpoint"] and not p["interface"].startswith("wgserver"):
                handshake, sent = found.get(p["interface"], (0, 0))
                found[p["interface"]] = (max(handshake, p["handshake"]),
                                         sent + p["tx"])
        self._tunnels = {i: t for i, t in self._tunnels.items() if i in found}
        for interface, (handshake, sent) in found.items():
            t = self._tunnels.setdefault(interface, {
                "since": now, "tx": sent, "sent_at": 0, "silent": 0,
                "down": False})
            if sent != t["tx"]:
                t["tx"], t["sent_at"] = sent, now
            heard = max(handshake, t["since"], self._online_since or 0)
            if handshake and now - handshake <= TUNNEL_UP_S:
                t["silent"] = 0
                if t["down"]:
                    t["down"] = False
                    self._end("vpn.up", tokens, now,
                              title="VPN connected",
                              body=f"{_tunnel_name(interface)} is up again.",
                              about=interface)
            elif now - heard > TUNNEL_DOWN_S and now - t["sent_at"] <= 60:
                # Twice in a row: after a pause the first packets go out
                # a moment before the new handshake is there.
                t["silent"] += 1
                if t["silent"] == 2 and not t["down"]:
                    t["down"] = True
                    self._fire("vpn.down", tokens, now,
                               title="VPN disconnected",
                               body=f"{_tunnel_name(interface)}: "
                                    f"the server does not answer.",
                               about=interface)
            else:
                t["silent"] = 0

    def _evaluate_quota(self, store, tokens: list[dict],
                        now: int) -> None:
        """Data used per SIM against the limit set on the router.
        Fires once per level and billing period. The level reached
        is kept in the DB - a restart must not repeat an alert that
        stays true for weeks."""
        if now < self._quota_due:
            return
        self._quota_due = now + QUOTA_EVERY_S
        for slot, used, limit in _sim_quotas():
            ratio = used / limit
            level = 100 if ratio >= 1 else 80 if ratio >= 0.8 else 0
            key = f"quota_level_{slot}"
            try:
                known = int(store.get_meta(key) or 0)
            except ValueError:
                known = 0
            if level < known:
                # New billing period or a raised limit. Right after a
                # boot the counter can also read low for a moment, so
                # believe it only when the next check agrees.
                if slot in self._quota_fell:
                    self._quota_fell.discard(slot)
                    store.set_meta(key, str(level))
                else:
                    self._quota_fell.add(slot)
                continue
            self._quota_fell.discard(slot)
            if level == known:
                continue
            store.set_meta(key, str(level))
            amount = (f"{used / 1024**3:.1f} of "
                      f"{limit / 1024**3:g} GB used.")
            if level == 100:
                self._fire("sim.data_100", tokens, now,
                           title=f"SIM {slot}: data limit reached",
                           body=amount)
            else:
                self._fire("sim.data_80", tokens, now,
                           title=f"SIM {slot}: 80% of data used",
                           body=amount)

    def _evaluate_clients(self, store, tokens: list[dict],
                          now: int) -> None:
        clients = _clients_now()
        if not clients:
            return
        fresh = set(store.unknown_clients([c["mac"] for c in clients]))
        # The first list ever seen is the starting point, not news.
        if store.get_meta("clients_seeded") != "1":
            store.remember_clients(sorted(fresh), now)
            store.set_meta("clients_seeded", "1")
            return
        # One that has left again before we looked stays unknown: it is
        # news when it comes back.
        new = [c for c in clients if c["mac"] in fresh and c["online"]]
        if new:
            store.remember_clients(sorted(c["mac"] for c in new), now)
        room = self._room("client.new", now)
        count = self._untold["client.new"] + len(new)
        if count > min(3, room) or count > len(new):
            if self._tell_number("client.new", count, room):
                self._fire("client.new", tokens, now,
                           title="New devices on the network",
                           body=f"{count} device{'s' if count > 1 else ''} "
                                f"joined for the first time.")
            return
        for c in new:
            name = _device_name(c["name"])
            shown = f'"{name}"' if name else "Unknown device"
            where = f" ({c['ip']})" if _is_ip(c["ip"]) else ""
            self._fire("client.new", tokens, now,
                       title="New device on the network",
                       body=f"{shown}{where} joined for the first time.")

    def _evaluate_sms(self, tokens: list[dict], now: int) -> None:
        # On GL.iNet 4.x firmware (Mudi 7, Slate 7) smsd writes
        # fresh SMS only into `incoming/`; the `sms_manager`
        # daemon archives them into `storage/` lazily - typically
        # only when the user reads them in the web UI.
        found: dict[str, tuple[float, str]] = {}
        for folder in SMS_FOLDERS:
            try:
                for f in os.scandir(folder):
                    found[f.name] = (f.stat().st_mtime, folder)
            except OSError:
                continue        # no such folder, or a file just moved
        # A file that moves between the two while we look is in neither
        # list. Those of the check before are still known.
        known = None if self._sms is None else self._sms | self._sms_before
        self._sms_before = self._sms or set()
        self._sms = set(found)
        if known is None:
            return
        messages = []
        for name in sorted(set(found) - known, key=found.get):
            written, folder = found[name]
            sender, body, slot = _read_sms_brief(name, folder)
            if body:
                messages.append((name, sender, body, slot))
            elif 0 <= now - written < 120:
                self._sms.discard(name)     # still being written
        room = self._room("sms.received", now)
        shown = messages[:SMS_AT_ONCE]
        if self._untold["sms.received"] or room < min(len(messages),
                                                      SMS_AT_ONCE + 1):
            shown = []
        for name, sender, body, slot in shown:
            # The sender is any word its owner likes, "Glint" too.
            sender = _one_line(sender)[:20]
            title = f"SMS from {sender}" if sender else "New SMS"
            if slot:
                title = f"{title} · SIM {slot}"
            # Truncate body to ~150 chars so APNs doesn't drop
            # multi-segment messages outright. Trailing ellipsis
            # makes the cut visible.
            snippet = body if len(body) <= 150 else body[:149] + "…"
            # The spool filename is GL.iNet's id of a message and
            # survives the move to storage/: a tap on the alert opens
            # exactly this one.
            self._fire("sms.received", tokens, now,
                       title=title, body=snippet,
                       extra_payload={"glint.sms_id": name})
        rest = self._untold["sms.received"] + len(messages) - len(shown)
        if self._tell_number("sms.received", rest, room - len(shown)):
            self._fire("sms.received", tokens, now, title="New SMS",
                       body=f"{rest} {'more ' if shown else ''}new message"
                            f"{'s' if rest > 1 else ''}.")

    # ---- helpers ----

    def _room(self, event: str, now: int) -> int:
        """How many alerts of a kind that strangers cause may go now."""
        left, at = self._allowance.get(event, (STRANGERS_AT_ONCE, now))
        left = min(STRANGERS_AT_ONCE,
                   left + max(0, now - at) / STRANGERS_EVERY_S)
        self._allowance[event] = (left, now)
        return int(left)

    def _tell_number(self, event: str, count: int, room: int) -> bool:
        """Whether `count` of them can be told in one alert now. If not,
        they wait for the next check."""
        self._untold[event] = 0 if room > 0 else count
        return count > 0 and room > 0

    def _withdraw(self, event: str, about: str = "") -> None:
        """No need any more to tell what still waits for the relay."""
        self._waiting = [a for a in self._waiting if a["key"] != event + about]

    def _end(self, event: str, tokens: list[dict], now: int,
             title: str, body: str, about: str = "") -> None:
        """Fire the event that ends another one. If the cooldown kept
        the beginning from the phones, the end only goes to the
        journal."""
        begun = _ENDS[event]
        self._withdraw(begun, about)
        self._fire(event, tokens if begun + about in self._told else [], now,
                   title=title, body=body, about=about)

    def _fire(self, event: str, tokens: list[dict], now: int,
              title: str, body: str,
              extra_payload: dict | None = None, about: str = "") -> None:
        """`about` is what the event is about when there can be several of
        them, such as tunnels."""
        key = event + about
        # Every event goes to syslog: the app's Logs page reads
        # `logread` and shows what the daemon decided and when. Whoever
        # else reads the log must not get the SMS with it.
        private = event.startswith("sms.")
        print(f"[glintd] event {event}: "
              + ("(not logged)" if private else f"{title} - {body}"),
              flush=True)
        # Before the cooldown: that only limits how often a phone
        # buzzes. A failed write must not cost the push.
        if not private and self._store is not None:
            try:
                self._store.add_event(event, title, body, now)
            except Exception as e:
                print(f"[glintd] journal write failed: {e}", flush=True)
        self._told.discard(key)
        if now - self.last_fire.get(event, 0) < COOLDOWN_S.get(event, 300):
            return
        self.last_fire[event] = now
        self._told.add(key)
        if event in self._allowance:
            left, at = self._allowance[event]
            self._allowance[event] = (left - 1, at)
        payload: dict[str, object] = {
            "aps": {
                "alert": {"title": title, "body": body},
                "sound": "default",
            },
            # Where a tap on the alert leads. The app checks it against
            # what the user has access to.
            "glint.target": "messages" if private else "dashboard",
            # Which router, for a phone that knows several.
            "glint.router_id": router_id() or "",
            **(extra_payload or {}),
        }
        for cohort, toks in recipients.batches(tokens, event).items():
            # Behind those that wait already, to keep the order.
            self._waiting.append({
                "event": event, "key": key, "cohort": cohort, "tokens": toks,
                "payload": payload, "until": now + RETRY_FOR_S, "ticket": {}})
        # Too many: the oldest go, first of those that strangers cause.
        over = max(0, len(self._waiting) - RETRY_KEEP)
        gone = sorted(range(len(self._waiting)), key=lambda i:
                      self._waiting[i]["event"] not in self._untold)[:over]
        self._waiting = [a for i, a in enumerate(self._waiting)
                         if i not in gone]
        if time.monotonic() >= self._no_try_before:
            self.send_waiting()

    def _send(self, alert: dict) -> bool:
        """False when the alert has not left the router."""
        if self._store is not None:
            # It may have waited: not to a phone that has been taken off
            # or has muted this since.
            now = recipients.batches(recipients.phones(self._store),
                                     alert["event"]).get(alert["cohort"], [])
            still = [t for t in alert["tokens"] if t in now]
            if still != alert["tokens"]:
                alert["tokens"], alert["ticket"] = still, {}
            if not still:
                return True
        platform, bundle_id, environment = alert["cohort"]
        delivered, dead = push(
            tokens=alert["tokens"], platform=platform, bundle_id=bundle_id,
            event=alert["event"], payload=alert["payload"],
            environment=environment, ticket=alert["ticket"])
        if self._store is not None:
            recipients.forget(self._store, dead, f"event {alert['event']}")
        return delivered is not None

    def send_waiting(self) -> None:
        """Called for every new alert, and when the relay was reached."""
        now = int(time.time())
        while self._waiting:
            if now <= self._waiting[0]["until"] \
                    and not self._send(self._waiting[0]):
                self._no_try_before = time.monotonic() + 10
                return
            self._waiting.pop(0)


def _duration(seconds: int) -> str:
    minutes = max(0, seconds) // 60
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _router_uptime() -> float | None:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _tunnel_name(interface: str) -> str:
    """As on the VPN page of the router's web admin."""
    _, rules = LiveActivityUpdater().route_rules()
    return next((r["name"] for r in rules
                 if r.get("via") == interface and r.get("name")), interface)


def _ubus(obj: str, method: str, args: str = "{}") -> dict:
    try:
        r = subprocess.run(["ubus", "call", obj, method, args],
                           capture_output=True, text=True, timeout=3.0)
        data = json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


TRAFFIC_CONFIG = "/etc/config/traffic.json"


def _sim_quotas() -> list[tuple[int, int, int]]:
    """(slot, used bytes, limit bytes) for each SIM that has a limit
    switched on. GL.iNet quotes the large numbers as strings."""
    try:
        with open(TRAFFIC_CONFIG) as f:
            rows = json.load(f)["cpu"]["limit"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    limits: dict[int, int] = {}
    for row in rows if isinstance(rows, list) else []:
        try:
            if row["enable"] is True and int(row["threshold"]) > 0:
                limits[int(row["slot"])] = int(row["threshold"])
        except (KeyError, TypeError, ValueError):
            continue
    if not limits:
        return []
    out = []
    traffic = _ubus("cellular.collect", "get_traffic",
                    '{"bus":"cpu"}').get("traffic")
    for row in traffic if isinstance(traffic, list) else []:
        try:
            slot, used = int(row["slot"]), int(row["traffic_total"])
        except (KeyError, TypeError, ValueError):
            continue
        if slot in limits:
            out.append((slot, used, limits[slot]))
    return sorted(out)


def _one_line(text: str) -> str:
    return " ".join("".join(ch if ch.isprintable() else " "
                            for ch in text).split())


DEVICE_NAME_MAX = 32


def _device_name(raw: str) -> str:
    """A device names itself, so whoever joins the Wi-Fi writes this
    part of an alert. Letters, digits, spaces, '-', '_' and
    apostrophes only, at most DEVICE_NAME_MAX of them: no line breaks,
    no addresses or links, nothing long enough to pass for a message
    of Glint's own. The caller puts it in quotes. "" when nothing is
    left."""
    kept = "".join(ch if ch.isalnum() or ch in "-_'’" else " "
                   for ch in str(raw or ""))
    name = " ".join(kept.split())
    if len(name) > DEVICE_NAME_MAX:
        name = name[:DEVICE_NAME_MAX - 3].rstrip() + "..."
    return name


def _is_ip(raw: str) -> bool:
    """An IPv4 or IPv6 address and nothing else. Checked by hand:
    `ipaddress` is not in every firmware's Python."""
    s = str(raw or "")
    if not s.isascii() or len(s) > 45:
        return False
    parts = s.split(".")
    if len(parts) == 4:
        return all(p.isdigit() and int(p) <= 255 for p in parts)
    return ":" in s and all(c in "0123456789abcdefABCDEF:." for c in s)


def _clients_now() -> list[dict]:
    """Devices GL.iNet's own client list knows, online or not. Empty
    on firmware without `gl-clients`."""
    rows = _ubus("gl-clients", "list").get("clients")
    if isinstance(rows, dict):
        rows = list(rows.values())
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        mac = str(row.get("mac") or "").lower()
        if mac:
            out.append({"mac": mac,
                        "ip": str(row.get("ip") or ""),
                        "name": str(row.get("name") or "").strip(),
                        "online": bool(row.get("online"))})
    return out


SMS_FOLDERS = ("/etc/spool/sms/incoming", "/etc/spool/sms/storage")


def _read_sms_brief(name: str, directory: str
                    ) -> tuple[str, str, int | None]:
    """Pull (sender, body, slot) out of one smstools file.
    Same RFC822-ish parse the iOS / Mac client does - header/body
    split on the first blank line, UCS2 bodies decoded as
    UTF-16BE. Returns ("", "", None) on any parse failure so the
    caller can decide to skip the notification.
    """
    path = f"{directory}/{name}"
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return "", "", None
    sep = raw.find(b"\n\n")
    if sep < 0:
        sep2 = raw.find(b"\r\n\r\n")
        if sep2 >= 0:
            head_b, body_b = raw[:sep2], raw[sep2 + 4:]
        else:
            head_b, body_b = raw, b""
    else:
        head_b, body_b = raw[:sep], raw[sep + 2:]

    headers: dict[str, str] = {}
    for line in head_b.decode("utf-8", errors="replace").splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            headers[k.strip()] = v.strip()

    alphabet = headers.get("Alphabet", "GSM").upper()
    if alphabet.startswith("UCS"):
        try:
            body = body_b.decode("utf-16-be", errors="replace") \
                         .rstrip("\x00")
        except Exception:  # noqa: BLE001
            body = body_b.decode("utf-8", errors="replace")
    else:
        body = body_b.decode("utf-8", errors="replace")
    body = body.strip()

    sender = headers.get("From", "")
    slot: int | None
    try:
        slot = int(headers.get("Slot", "")) or None
    except ValueError:
        slot = None
    return sender, body, slot
