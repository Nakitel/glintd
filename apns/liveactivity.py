"""Periodic Live Activity content updater. Runs alongside the
threshold engine in the daemon's tick loop. For every registered
`ios.liveactivity` token, builds a ContentState payload from the
latest hot samples and pushes via the relay.

APNs Live Activity payload shape:

    {
      "aps": {
        "timestamp": <unix s>,
        "event": "update",          # or "end"
        "content-state": { ... },   # fields the widget extension
                                    # decodes - must match the
                                    # iOS app's ConnectionAttributes
                                    # exactly, byte-for-byte.
        "stale-date": <unix s>,
        "dismissal-date": <unix s>  # only on event="end"
      }
    }

We update every 60 s while at least one LA token is registered.
The widget extension's lock-screen UI uses `Text(date:.relative)`
for the timestamp, so the user sees a ticking "12 sec ago" between
our discrete updates without us having to push faster.

iOS gives an app a budget of urgent updates. Most of ours only bring
fresh numbers and are not urgent: the relay sends `la.refresh` with low
priority, and iOS delivers it when that costs little. `la.update` is
delivered at once. It is for a change one wants to see, and for every
fourth minute, before the phone calls the numbers stale.
"""
from __future__ import annotations
import json
import os
import subprocess
import time
from glintd.apns.recipients import cohorts as token_cohorts, forget
from glintd.apns.relay_client import push as relay_push, router_id
from glintd.collectors import pings, uplink
from glintd.collectors.signal import cells, selected_slot
from glintd.collectors.tunnels import parse as parse_peers


STALE_AFTER_S = 5 * 60


class LiveActivityUpdater:
    """One push a minute to all Live Activities of this router."""

    MIN_INTERVAL_S = 60
    URGENT_EVERY_S = 4 * 60 - 5

    def __init__(self):
        # Monotonic: the clock is set some time after the boot. A single
        # router fans out to one user's devices, all at once.
        self.next_push: float = 0.0
        self.next_urgent: float = 0.0
        self._shown: tuple | None = None
        # {(tunnel, server): (asked at, answer)}
        self._public_ip: dict = {}

    def tick(self, store, caps) -> None:
        now = time.monotonic()
        if now < self.next_push:
            return
        cohorts = token_cohorts(store, ("ios.liveactivity",))
        if not cohorts:
            return
        # Before the attempt and whatever comes of it: a relay that
        # fails must not be asked every second.
        self.next_push = now + self.MIN_INTERVAL_S

        state = self._content_state(store, caps)
        # What the devices behind the router get while their internet
        # goes through a tunnel; `firstPingMs` is the direct way.
        via = state.get("exitTunnel")
        state["tunnelPingMs"] = pings.through(via) if via else None
        shown = tuple(state.get(k) for k in (
            "status", "wanKind", "uplinkKind", "exitTunnel", "activeTunnel",
            "batteryCharging"))
        urgent = shown != self._shown or now >= self.next_urgent
        stamp = int(time.time())
        payload = {
            "aps": {
                "timestamp": stamp,
                "event": "update",
                "content-state": state,
                # A router without internet cannot say so: its next
                # update simply does not come. Five missed ones and
                # the phone stops showing the last numbers as current.
                "stale-date": stamp + STALE_AFTER_S,
            },
        }
        delivered = False
        for (plat, bid, env), tokens in cohorts.items():
            ok, dead = relay_push(
                tokens=tokens,
                platform=plat,
                bundle_id=bid,
                event="la.update" if urgent else "la.refresh",
                payload=payload,
                environment=env,
            )
            delivered = delivered or bool(ok)
            # The token of an activity dies with it, 8 hours after the
            # start at the latest.
            forget(store, dead, "a Live Activity update")
        if urgent and delivered:
            self._shown = shown
            self.next_urgent = now + self.URGENT_EVERY_S

    def _content_state(self, store, caps) -> dict:
        """Build the dict that the widget extension's
        `ConnectionAttributes.ContentState` decodes from. Field
        names must be EXACT - even a typo silently fails to
        decode and the lock screen sticks on the previous tile.

        Three classes of source:
          1. Latest hot-tier sample (battery / signal / ping).
          2. Adjacent-sample delta (throughput → Mbps).
          3. Live ubus / wg poll (carrier, band, active tunnel,
             public IP). These aren't in the rolled-up store
             because we don't graph them; pulling on each LA
             tick is cheap (≤ 100 ms total).
        """
        latest = self._latest_values(store, [
            "battery.pct", "battery.charging",
        ])
        # This runs on the router, so the router is there. Without
        # replies it is the internet that is missing.
        status = "healthy" if self._any_ping_alive(store) else "degraded"
        ping_ms = self._ping_ms(store)

        dev = uplink.default_route_dev()
        kind = uplink.kind(dev) if dev else ""
        # The SIM in use: the connected one, else the one it is set to.
        slots = cells() if caps.has_modem else {}
        sim = next((n for n, c in slots.items() if c["online"]), None)
        if sim is None and slots:
            sim = selected_slot()
        cell = slots.get(sim, {}) if kind == "cellular" else {}
        # What the app calls the link, and the widgets' two names for it.
        link, wan_kind, uplink_kind = {
            "cellular": (cell.get("tech") or "mobile data", "cellular",
                         f"sim{sim}" if sim else "cellular"),
            "ethernet": ("Ethernet", "ethernet", "ethernet"),
            "wifi": ("Wi-Fi", "wifi", "wifi-repeater"),
            "tethering": ("tethering", "tethering", "tethering"),
        }.get(kind, (None, "-", None))

        # Throughput - daemon stores cumulative byte counters;
        # we synthesise a Mbps from the last two samples on the
        # interface the internet goes through.
        wan_iface = dev or self._guess_wan_iface(caps)
        rx_mbps = self._mbps_delta(store, wan_iface, "rx_bytes")
        tx_mbps = self._mbps_delta(store, wan_iface, "tx_bytes")

        tunnels = self._tunnels_up()
        names, via = self._tunnel_routes(tunnels, dev)
        public_ip, ip_geo, country = self._public_address(
            via, tunnels.get(via or ""))
        active_tunnels = [names.get(t, t) for t in tunnels]
        active_tunnel = (names.get(via, via) if via
                         else active_tunnels[0] if active_tunnels else None)

        charging = (latest.get("battery.charging") or 0) > 0.5
        pct = latest.get("battery.pct")

        # Unread SMS - files in `incoming/` are messages the
        # GL.iNet web UI hasn't moved into `storage/` yet (the
        # "mark read" action does the move). Counting the dir is
        # cheaper than parsing smstools state and gives the widget
        # a fresh badge on every snapshot push.
        try:
            unread = len(os.listdir("/etc/spool/sms/incoming"))
        except OSError:
            unread = 0

        return {
            "status":          status,
            "routerModel":     friendly_model(caps.model),
            "capturedAt":      int(time.time()),
            "firstPingMs":     ping_ms,
            "signalRSRPdBm":   int(cell["rsrp"])
                if cell.get("rsrp") is not None else None,
            "carrier":         cell.get("carrier"),
            "band":            cell.get("band"),
            "link":            link,
            "wanKind":         wan_kind,
            "uplinkKind":      uplink_kind,
            "activeSim":       sim,
            "publicIP":        public_ip,
            "ipGeo":           ip_geo,
            "country":         country,
            # The tunnel the internet goes through. Without one, the
            # first that is up: apps before 1.2.6 know only this
            # field, newer ones read `throughVPN` first.
            "activeTunnel":    active_tunnel,
            "activeTunnels":   active_tunnels,
            "throughVPN":      via is not None,
            "tunnelsUp":       len(tunnels),
            # By interface, for the buttons in Control Center.
            "exitTunnel":      via,
            "upTunnels":       list(tunnels),
            "routerId":        router_id(),
            "batteryPercent":  int(pct) if pct is not None else None,
            "batteryCharging": charging,
            "batteryLeft":     None if charging or pct is None
                else self._battery_left(store, caps, pct),
            "rxMbps":          rx_mbps,
            "txMbps":          tx_mbps,
            "onBatteryFor":    None if charging
                else self._on_battery_for(store),
            "unreadSmsCount":  unread if unread > 0 else None,
        }

    # ---- Hot-tier readers ----

    def _latest_values(self, store, metrics: list[str]) -> dict[str, float | None]:
        out: dict[str, float | None] = {m: None for m in metrics}
        if not metrics:
            return out
        ph = ",".join("?" * len(metrics))
        cur = store.conn.execute(
            f"SELECT metric, value FROM samples_hot "
            f"WHERE metric IN ({ph}) "
            f"AND ts >= ? "
            f"ORDER BY ts DESC",
            (*metrics, int(time.time()) - 120))
        for row in cur:
            if out.get(row["metric"]) is None:
                out[row["metric"]] = row["value"]
        return out

    def _any_ping_alive(self, store) -> bool:
        """Any pings.* row in the last 90 s window means at least
        one host responded. The pings collector only writes on
        successful replies - a gap is the failure signal."""
        cutoff = int(time.time()) - 90
        row = store.conn.execute(
            "SELECT 1 FROM samples_hot "
            "WHERE metric LIKE 'pings.%.rtt_ms' AND ts >= ? LIMIT 1",
            (cutoff,)).fetchone()
        return row is not None

    def _ping_ms(self, store) -> int | None:
        """The middle one of the hosts' last replies, as in the app."""
        rows = store.conn.execute(
            "SELECT value, MAX(ts) FROM samples_hot "
            "WHERE metric LIKE 'pings.%.rtt_ms' AND ts >= ? "
            "GROUP BY metric ORDER BY value",
            (int(time.time()) - 90,)).fetchall()
        return max(1, int(rows[len(rows) // 2]["value"])) if rows else None

    def _mbps_delta(self, store, iface: str | None, suffix: str) -> float | None:
        """Pull last two cumulative byte samples for one iface,
        return the delta-rate in Mbps. Returns None when the
        iface name is unknown, or when we don't have two adjacent
        samples (router just rebooted / iface just appeared)."""
        if not iface:
            return None
        metric = f"throughput.{iface}.{suffix}"
        rows = store.conn.execute(
            "SELECT ts, value FROM samples_hot "
            "WHERE metric = ? ORDER BY ts DESC LIMIT 2",
            (metric,)).fetchall()
        if len(rows) < 2:
            return None
        # rows[0] = newest, rows[1] = older.
        dt = max(1, rows[0]["ts"] - rows[1]["ts"])
        delta_bytes = max(0, rows[0]["value"] - rows[1]["value"])
        # bytes/sec → Mbps: × 8 / 1e6
        return round(delta_bytes / dt * 8 / 1_000_000, 2)

    def _on_battery_for(self, store) -> str | None:
        """Time since the charger was last seen, "1h 16m" or "12m".
        None when that is further back than the samples reach."""
        row = store.conn.execute(
            "SELECT MAX(ts) AS ts FROM ("
            "SELECT ts FROM samples_hot "
            " WHERE metric = 'battery.charging' AND value > 0.5 "
            "UNION ALL SELECT ts FROM samples_warm "
            " WHERE metric = 'battery.charging' AND max_v > 0.5 "
            "UNION ALL SELECT ts FROM samples_cool "
            " WHERE metric = 'battery.charging' AND max_v > 0.5)"
            ).fetchone()
        if row["ts"] is None:
            return None
        return self._duration(int(time.time()) - row["ts"])

    def _battery_left(self, store, caps, pct: float) -> str | None:
        """Time until empty at the draw of the last minutes. Only for
        the model whose battery capacity is known."""
        if friendly_model(caps.model) != "Mudi 7":
            return None
        draw = sorted(abs(r["value"]) * 1000 for r in store.conn.execute(
            "SELECT value FROM samples_hot "
            "WHERE metric = 'battery.current_a' AND ts >= ?",
            (int(time.time()) - 300,)))
        ma = draw[len(draw) // 2] if draw else 0
        return self._duration(5380 * pct / 100 / ma * 3600) if ma >= 30 else None

    @staticmethod
    def _duration(seconds: float) -> str:
        m = max(0, int(seconds)) // 60
        return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"

    # ---- Live (subprocess) readers ----

    def _guess_wan_iface(self, caps) -> str | None:
        """Heuristic: prefer the iface whose name screams "WAN"
        (wwan* / 4g* / wan*). Fall back to the first ethernet
        port the cap probe found (eth0 on Mudi). Conscious
        trade-off: on a Wi-Fi-only multi-WAN box we'd want a
        smarter pick, but Live Activity's single Mbps line means
        we have to choose *one* number anyway."""
        for p in caps.ethernet_ports:
            n = p.name.lower()
            if n.startswith(("wwan", "4g", "wan")):
                return p.name
        if caps.ethernet_ports:
            return caps.ethernet_ports[0].name
        return None

    # Public addresses rarely change and ipinfo.io allows about 1000
    # requests a day per address, so an answer is kept for 5 min.
    _PUBLIC_IP_TTL_S = 300
    _PUBLIC_IP_RETRY_S = 60

    def _public_address(self, tunnel: str | None, peer: str | None
                        ) -> tuple[str | None, str | None, str | None]:
        """(address, "City, Region, UA · Carrier", "UA") of the direct
        exit, or of `tunnel`'s. `peer` is the server it is connected
        to: another one can be in another country."""
        key, now = (tunnel, peer), time.monotonic()
        asked_at, answer = self._public_ip.get(key, (-1e9, None))
        if now - asked_at < (self._PUBLIC_IP_TTL_S if answer
                             else self._PUBLIC_IP_RETRY_S):
            return answer or (None, None, None)
        fresh = self._ask_public_address(tunnel)
        if fresh is None and answer:
            # One failed request does not change where we are.
            asked_at = now - self._PUBLIC_IP_TTL_S + self._PUBLIC_IP_RETRY_S
        else:
            asked_at, answer = now, fresh
        # Only the current exit: peers change, the cache should not grow.
        self._public_ip = {key: (asked_at, answer)}
        return answer or (None, None, None)

    def _ask_public_address(self, tunnel: str | None
                            ) -> tuple[str, str | None, str | None] | None:
        # The router's own requests do not follow the rules that send
        # its clients into a tunnel, so a tunnel is asked by name.
        rc, out = self._run(
            ["curl", "-fsS", *(["--interface", tunnel] if tunnel else []),
             "--connect-timeout", "3", "--max-time", "5",
             "https://ipinfo.io/json"], 6)
        try:
            data = json.loads(out) if rc == 0 else None
        except ValueError:
            data = None         # a captive portal's page
        if not isinstance(data, dict) or not data.get("ip"):
            return None
        place = ", ".join(str(data[k]) for k in ("city", "region", "country")
                          if data.get(k))
        org = str(data.get("org") or "")
        if org.startswith("AS"):        # "AS12345 Foo Bar" -> "Foo Bar"
            org = org.partition(" ")[2] or org
        return (data["ip"], " · ".join(x for x in (place, org) if x) or None,
                data.get("country") or None)

    def _tunnels_up(self) -> dict[str, str]:
        """WireGuard interfaces with a handshake in the last 3 min, in
        the router's order, each with its server's address."""
        rc, out = self._run(["wg", "show", "all", "dump"], 1.0)
        up: dict[str, str] = {}
        now = int(time.time())
        for p in parse_peers(out) if rc == 0 else ():
            if p["handshake"] and now - p["handshake"] < 180:
                up.setdefault(p["interface"], p["endpoint"])
        return up

    def route_key(self, store) -> tuple:
        """Changes when the traffic starts to take another way: another
        SIM or uplink, or into or out of a tunnel."""
        row = store.conn.execute(
            "SELECT value FROM samples_hot WHERE metric = 'internet.kind' "
            "ORDER BY ts DESC LIMIT 1").fetchone()
        up = self._tunnels_up()
        _, via = self._tunnel_routes(up, uplink.default_route_dev())
        return (row["value"] if row else None, via, up.get(via or ""))

    def _tunnel_routes(self, up: dict[str, str], dev: str
                       ) -> tuple[dict[str, str], str | None]:
        """The tunnels' names from the router's web page, and the one
        the clients' internet goes through, if any. The same rules as
        the app's `InternetTunnel`: a tunnel can be up and lead only
        to an office or a home."""
        if dev in up:
            return {}, dev          # older firmware: the main route
        if not up:
            return {}, None
        is_on, rules = self.route_rules()
        names = {r["via"]: r["name"] for r in rules
                 if r.get("via") and r.get("name")}
        wanted = [r["via"] for r in rules
                  if is_on and r.get("enabled") == "1"
                  and r.get("via") in up and not r.get("to")]
        if wanted:
            _, routes = self._run(
                ["ip", "-4", "route", "show", "table", "all"], 2.0)
            defaults = [r.split() for r in routes.splitlines()
                        if r.startswith("default ")]
            for iface in wanted:
                if any(iface in r for r in defaults):
                    return names, iface
        return names, None

    def kill_switch(self, tunnel: str) -> bool:
        """Whether the router blocks the internet when `tunnel` drops."""
        return any(r.get("via") == tunnel and r.get("enabled") == "1"
                   and r.get("killswitch") == "1"
                   for r in self.route_rules()[1])

    def route_rules(self) -> tuple[bool, list[dict[str, str]]]:
        """The VPN page's master switch and its rules."""
        _, uci = self._run(["uci", "show", "route_policy"], 2.0)
        rules: dict[str, dict[str, str]] = {}
        is_on = True
        for line in uci.splitlines():
            key, _, value = line.partition("=")
            value = value.strip("'")
            if key == "route_policy.global.enabled":
                is_on = value != "0"
            elif key.startswith("route_policy.@rule[") and "]." in key:
                section, _, option = key.partition("].")
                rules.setdefault(section, {})[option] = value
        return is_on, list(rules.values())

    @staticmethod
    def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=timeout, check=False)
            return r.returncode, r.stdout
        except (OSError, subprocess.TimeoutExpired):
            return 1, ""


# Mapping of GL.iNet SoC/SKU strings → human-readable router name. The
# kernel's `/tmp/sysinfo/model` is verbose ("GL.iNet E5800, Qualcomm
# Technologies, Inc. SDXPINN IDP MBB") and gets line-wrapped on the
# lock screen. Keys are case-folded substrings. Add new rows here as we
# verify them.
_MODELS = (
    ("e5800",      "Mudi 7"),
    ("e750v2",     "Mudi V2"),
    ("e750",       "Mudi"),
    ("xe3000",     "Puli AX"),
    ("x3000",      "Spitz AX"),
    ("be9300",     "Flint 3"),
    ("be3600",     "Slate 7"),
    ("mt6000",     "Flint 2"),
    ("axt1800",    "Slate AX"),
    ("mt3000",     "Beryl AX"),
    ("mt2500",     "Brume 2"),
    ("mt1300",     "Beryl"),
    ("ar750s",     "Slate"),
    ("mt300n-v2",  "Mango"),
)


def friendly_model(raw: str | None) -> str:
    """"Mudi 7". For a model not in the table, the kernel's name up to
    the first comma: "GL.iNet E5800, Qualcomm..." → "GL.iNet E5800"."""
    text = (raw or "").lower()
    return next((name for key, name in _MODELS if key in text),
                (raw or "").split(",", 1)[0].strip() or "Router")
