"""Widget-snapshot push. Sibling of `LiveActivityUpdater` but for
the static Home Screen / Lock Screen widget surface.

Why a separate channel:
  * Live Activity pushes need an ALIVE Activity on the device -
    one that the user explicitly started from "Monitor connection".
    Most users won't do that for "I just want my widget to be
    fresh"; they install the widget and walk away.
  * iOS has hourly silent-push budgets that are SEPARATE per type.
    Burning the LA budget on widget refresh would cap the LA
    throughput in a bad-network event (the case that matters most).
  * Widget snapshots can use `apns-push-type: background` (the
    relay routes this when `event` starts with `widget.`), which
    iOS allows without a foreground Activity and rate-limits more
    permissively (~3/h sustained, bursts up to ~10/h).

Adaptive cadence (battery-aware):

    Charging        →  5 min  cadence
    On battery      → 15 min  cadence
    Idle (no change)→  skip   (don't push if payload identical to
                                last successful one - saves Apple's
                                budget and the router's 4G airtime)
    Traffic takes   →  within a minute, for the Control Center
    another way        buttons that show the SIM and the country

The "no change" detection compares a STABLE FINGERPRINT of the
payload (excluding capturedAt/timestamp). Without that exclusion
every tick would look "different" on the timestamp alone and we'd
push uselessly forever.
"""
from __future__ import annotations
import hashlib
import json
import time
from typing import Any
from glintd.apns.recipients import cohorts as token_cohorts
from glintd.apns.relay_client import push as relay_push
from glintd.apns.thresholds import _clients_now


class SnapshotPusher:
    """One instance per daemon, lifecycle managed alongside the
    threshold engine. Reuses the LiveActivityUpdater's state-builder
    so both surfaces stay in lock-step on field semantics."""

    # Cadence floors. The daemon's `_tick` runs ~every 5 s - these
    # are the soonest we'll consider sending another push.
    MIN_INTERVAL_CHARGING_S = 5 * 60
    MIN_INTERVAL_BATTERY_S  = 15 * 60
    # Forced re-push interval even if payload looks identical. iOS
    # widgets visibly age via `Text(date:.relative)` - a stale
    # snapshot looks broken to the user even if the underlying state
    # hasn't moved. After this many seconds we re-push regardless.
    HEARTBEAT_S = 60 * 60
    # How often to look whether the traffic takes another way, and the
    # least time between two pushes caused by that.
    LOOK_EVERY_S = 30
    MIN_INTERVAL_CHANGE_S = 2 * 60

    def __init__(self, live_activity):
        # Borrow the LA's payload builder. We don't want to
        # re-implement carrier / public-IP / tunnel poll three times.
        self._la = live_activity
        self.last_push_at: float = 0.0
        self.last_payload_hash: str | None = None
        self._route: tuple | None = None
        self._next_look: float = 0.0

    def tick(self, store, caps) -> None:
        now = time.time()
        # Fast bail: any registered widget-capable tokens at all?
        # Widget-snapshot push uses the same `push_tokens` rows as
        # alert pushes (platform="ios" / "macos") - the relay
        # decides push-type from the event string, not the platform.
        cohorts = token_cohorts(store, ("ios", "macos"))
        if not cohorts:
            return

        # Battery-aware cadence. Read straight from the latest hot
        # sample - if the metric is missing (Wi-Fi-only board with
        # no MCU) we treat it as "charging" because such routers are
        # always on mains power. That keeps the more-frequent
        # cadence on tabletop installs and avoids false-positive
        # 15-min throttling there.
        charging = self._is_charging(store)
        min_interval = (self.MIN_INTERVAL_CHARGING_S if charging
                        else self.MIN_INTERVAL_BATTERY_S)
        if now >= self._next_look:
            self._next_look = now + self.LOOK_EVERY_S
            route = self._la.route_key(store)
            if self._route is None:
                self._route = route
            if route != self._route \
                    and now - self.last_push_at >= self.MIN_INTERVAL_CHANGE_S:
                self._route = route
                min_interval = 0
        if now - self.last_push_at < min_interval:
            return

        # Build the payload from the LA's helper to avoid
        # duplicating the carrier / public-IP / tunnel poll. The
        # widget's WidgetSnapshot decoder is a strict subset of the
        # LA's ContentState (no rxMbps / txMbps / onBatteryFor yet),
        # so passing the wider dict through just means a few keys
        # the widget ignores via Codable's default unknown-key skip.
        state = self._la._content_state(store, caps)

        # Fields the Swift `WidgetSnapshot` Codable decoder requires
        # but `_content_state` doesn't currently emit. Without these
        # the iOS push handler bails at `JSONDecoder.decode` with
        # `keyNotFound` and the snapshot file never gets written -
        # widget shows the previous (stale) data and the device's
        # diagnostic ledger surfaces "decode-fail". The defaults
        # here mirror Swift's `WidgetSnapshot.init` defaults so
        # absence-side semantics match between local and pushed
        # payloads.
        state.setdefault("tunnelKillswitch", False)
        state.setdefault("batteryTimeRemaining", state.get("batteryLeft"))
        state.setdefault("schema", 1)
        # Devices online behind the router, for the round Lock Screen
        # widget. The Live Activity has no use for them, so only this
        # push asks. Without it each push would blank the count the
        # app wrote.
        state.setdefault("clientsCount", _clients_online())

        fingerprint = self._fingerprint(state)
        # Heartbeat override: even if the user's parked their router
        # at the same numbers, we re-push every HEARTBEAT_S so the
        # widget's relative timestamp doesn't drift past "1 hour ago"
        # and look broken. Without the override the user could leave
        # for the day and come home to a "5 hours ago" widget that
        # technically reflects current truth.
        elapsed = now - self.last_push_at
        if (fingerprint == self.last_payload_hash
                and elapsed < self.HEARTBEAT_S):
            return

        # Anchor BEFORE attempting the push so a flaky relay doesn't
        # turn into a per-tick retry loop. Same rationale as the
        # rate-limit anchor in `LiveActivityUpdater.tick`.
        self.last_push_at = now

        invalid: list[str] = []
        any_ok = False
        total_tokens = sum(len(v) for v in cohorts.values())
        for (plat, bid, env), tokens in cohorts.items():
            ok, dead = relay_push(
                tokens=tokens,
                platform=plat,
                bundle_id=bid,
                event="widget.snapshot",
                # The widget snapshot push-type is `background` per
                # APNs spec - set in the relay based on the
                # `widget.` event prefix. The payload MUST carry
                # `aps.content-available: 1` for iOS to wake the
                # app delegate's `didReceiveRemoteNotification`.
                # `aps.alert` and `aps.sound` are intentionally
                # absent - including either turns this into a
                # visible push and Apple rejects the priority=5
                # combo.
                payload={
                    "aps": {
                        "content-available": 1,
                    },
                    "glint.snapshot": state,
                },
                environment=env,
            )
            invalid.extend(dead)
            any_ok = any_ok or ok
        # Only update the dedup hash on at-least-one-success; a
        # blanket prune (all tokens 410'd) shouldn't lock us into
        # "skip next tick" because the next snapshot might land on
        # a fresh token that the user installs in the meantime.
        if invalid and len(invalid) == total_tokens:
            self.last_payload_hash = None
        else:
            self.last_payload_hash = fingerprint
        # One log line per successful tick. Cadence is 5-15 min so
        # this won't flood. Lets ops verify the pipeline works
        # without scraping the relay's journal - and gives us a
        # local timeline if APNs starts dropping pushes silently.
        print(f"[glintd] widget.snapshot push: ok={any_ok} "
              f"tokens={total_tokens} invalid={len(invalid)} "
              f"heartbeat={'yes' if elapsed >= self.HEARTBEAT_S else 'no'}",
              flush=True)

        if invalid:
            try:
                placeholders = ",".join("?" for _ in invalid)
                store.conn.execute(
                    f"DELETE FROM push_tokens WHERE token IN "
                    f"({placeholders})",
                    invalid)
                print(f"[glintd] pruned {len(invalid)} APNs-rejected "
                      f"widget-snapshot token(s)", flush=True)
            except Exception as e:
                print(f"[glintd] widget-snapshot prune failed: {e}",
                      flush=True)

    # ---- helpers ----

    def _is_charging(self, store) -> bool:
        """True when the latest battery.charging hot row says >0.5,
        OR there's no battery row at all (Wi-Fi-only mains-powered
        router). Querying both metrics in one statement keeps the
        check to a single SQL round-trip."""
        try:
            row = store.conn.execute(
                "SELECT value FROM samples_hot "
                "WHERE metric = 'battery.charging' "
                "ORDER BY ts DESC LIMIT 1").fetchone()
        except Exception:
            return True  # safe-default: more-frequent cadence
        if row is None:
            return True
        return row["value"] > 0.5

    def _fingerprint(self, state: dict[str, Any]) -> str:
        """Stable hash of the meaningful payload fields. Excludes
        any field that would change every tick (capturedAt is a
        Unix-seconds counter - including it would defeat the dedup
        outright). Sort keys to be order-stable across Python
        dict-iteration order changes."""
        ignore = {"capturedAt"}
        slim = {k: v for k, v in state.items() if k not in ignore}
        blob = json.dumps(slim, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()


def _clients_online() -> int | None:
    """Devices online now. None on firmware without GL.iNet's client
    list, which would otherwise read as nobody being connected."""
    rows = _clients_now()
    return sum(1 for c in rows if c["online"]) if rows else None
