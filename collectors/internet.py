"""Active uplink kind + median ping latency, once per tick.

Feeds the Internet detail card's iface-timeline + connection-
quality strips. Each Glint client that opens the detail card
asks the daemon for the historical window via
`get_internet_history` (RPC); the daemon serves bucketed data
from sqlite without re-probing.

We collect three series:

  * `internet.kind` - integer code for the active uplink type
    at this moment (0 unknown, 1 ethernet, 2 wifi, 3 cellular,
    4 tethering). The kind RPC returns it as a string label;
    storage keeps it numeric so the warm/cool roll-ups produce
    sensible "most common kind in this minute" via mode.

  * `internet.latency_ms` - median across all configured ping
    hosts at this tick. Same hosts as the pings collector;
    median (not mean) so one slow host doesn't drag the
    headline number.

  * `internet.loss_pct` - aggregate packet loss across all
    configured hosts. Computed as `(sent - received) / sent`,
    in 0-100 percent. The app uses this as the second input to
    its connection-quality classifier (latency OR loss = poor).

Both come from the round of pings that the `pings` collector records
host by host, so the two must keep the same INTERVAL_SEC.
"""
from __future__ import annotations
import re
import subprocess
from glintd.collectors import pings
from glintd.collectors.signal import network_info


NAME = "internet"
INTERVAL_SEC = 15


_KIND_CODE = {
    "unknown":       0,
    "ethernet":      1,
    "wifi":          2,
    # Generic "cellular" kept for routers where we can't tell the
    # active SIM slot. New installs typically resolve to one of
    # the slot-specific codes below.
    "cellular":      3,
    "tethering":     4,
    "cellular_sim1": 5,
    "cellular_sim2": 6,
}

# Last SIM slot (1/2) we positively resolved. Carried forward across
# ticks so a brief detection gap on a cellular link doesn't emit a
# generic-"cellular" sliver between two same-SIM segments. 0 = never
# resolved yet.
_last_cellular_slot = 0


def requires(caps) -> bool:
    # Always-on. Even a Wi-Fi-only repeater has *some* uplink
    # kind to record (wifi vs ethernet vs nothing).
    return True


def collect(caps) -> dict[str, float]:
    out: dict[str, float] = {}
    kind = _detect_active_kind(caps)
    out["internet.kind"] = float(_KIND_CODE.get(kind, 0))
    latency, loss = _ping_aggregate()
    if latency is not None:
        out["internet.latency_ms"] = latency
    if loss is not None:
        out["internet.loss_pct"] = loss
    return out


def _detect_active_kind(caps) -> str:
    """Best-effort uplink classification by examining the kernel
    default route and matching the egress device against known
    interface families. We deliberately don't read uci - the
    kernel routing table is the truth even when the user has
    weird custom routes.

    Cellular returns differ depending on whether we can resolve
    the active SIM slot:
        - "cellular_sim1" / "cellular_sim2" when the modem reports
          an online slot (lets the client paint per-SIM segments)
        - "cellular" generic fallback when ubus / gl_modem can't
          tell us (e.g. older firmware, single-SIM device)
    """
    dev = _default_route_dev()
    if not dev:
        return "unknown"
    name = dev.lower()
    if name.startswith(("wwan", "qmi", "modem", "rmnet")):
        global _last_cellular_slot
        slot = _detect_active_sim_slot()
        if slot in (1, 2):
            _last_cellular_slot = slot
        elif _last_cellular_slot in (1, 2):
            # Slot momentarily unresolvable - during a reconnect or
            # SIM handover the modem drops `ipv4.ip` for a tick or two
            # before the new session is up. The link is still
            # cellular, so carrying the last known slot keeps the
            # timeline on the same SIM instead of flickering to a
            # generic "Cellular" sliver between two same-SIM stretches
            # (which read as a spurious third uplink type in the
            # legend). Generic "cellular" is reserved for the case we
            # have genuinely *never* resolved a slot - e.g. a
            # single-SIM device whose firmware never reports one.
            slot = _last_cellular_slot
        if slot == 1:
            return "cellular_sim1"
        if slot == 2:
            return "cellular_sim2"
        return "cellular"
    if name.startswith(("usb",)):
        return "tethering"
    if name.startswith(("wlan", "sta", "wifi")):
        return "wifi"
    if name.startswith(("eth", "wan", "lan")):
        return "ethernet"
    return "unknown"


def _detect_active_sim_slot() -> int:
    """Return 1 or 2 for the currently-online SIM slot; 0 when
    indeterminate. Reads from `cellular.network info` on GL.iNet
    firmware; falls back to `gl_modem -s status` for older builds.
    The result feeds straight into the kind code emitted by
    `collect()`.
    """
    data = network_info()
    # New shape: {"networks": [{"slot": "1", "ipv4": {"ip": ...}, ...}]}
    #
    # Mudi 7 firmware doesn't emit a `status` field on each
    # network entry, only the network_mode + payload itself.
    # The reliable signal is "this slot has a real IPv4
    # address assigned" - if it does, that's the slot
    # currently providing the data session. Status is checked
    # only as a fallback for firmwares that do emit it.
    networks = data.get("networks")
    if isinstance(networks, list):
        for n in networks:
            if not isinstance(n, dict):
                continue
            try:
                s = int(n.get("slot", 0))
            except (TypeError, ValueError):
                continue
            if s not in (1, 2):
                continue
            ipv4 = n.get("ipv4") or {}
            if isinstance(ipv4, dict) and ipv4.get("ip"):
                return s
            status = str(n.get("status", "")).lower()
            if status in ("online", "connected", "registered"):
                return s
    # Older shape: {"sim1": {...}, "sim2": {...}}
    for key in ("sim1", "sim2"):
        entry = data.get(key)
        if isinstance(entry, dict):
            ipv4 = entry.get("ipv4") or {}
            if isinstance(ipv4, dict) and ipv4.get("ip"):
                return 1 if key == "sim1" else 2
            status = str(entry.get("status", "")).lower()
            if status in ("online", "connected", "registered"):
                return 1 if key == "sim1" else 2
    # Fallback: gl_modem CLI on builds without `cellular.network`
    # ubus method. `gl_modem -s status` prints `Slot: N` somewhere
    # in the output; one regex extract is enough.
    try:
        r = subprocess.run(
            ["gl_modem", "-s", "status"],
            capture_output=True, text=True, timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if r.returncode == 0:
        m = re.search(r"\bSlot\s*[:=]\s*(\d+)", r.stdout, re.IGNORECASE)
        if m:
            try:
                s = int(m.group(1))
                if s in (1, 2):
                    return s
            except ValueError:
                pass
    return 0


def _default_route_dev() -> str:
    """Return the iface name carrying the default IPv4 route, or
    empty string when no default route is installed (offline)."""
    try:
        r = subprocess.run(
            ["ip", "-4", "route", "show", "default"],
            capture_output=True, text=True, timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode != 0:
        return ""
    # First line of `ip route show default`:
    #   default via 192.168.50.1 dev eth0 proto static metric 0
    for line in r.stdout.splitlines():
        parts = line.split()
        if "dev" in parts:
            i = parts.index("dev")
            if i + 1 < len(parts):
                return parts[i + 1]
    return ""


def _ping_aggregate() -> tuple[float | None, float | None]:
    """Median latency and overall loss in percent across the hosts of
    this round. Either can be None."""
    round_ = pings.measure().values()
    latencies = sorted(rtt for _, _, rtt in round_ if rtt is not None)
    n = len(latencies)
    sent = sum(s for s, _, _ in round_)
    received = sum(r for _, r, _ in round_)
    # `statistics` does not load on the router: OpenWrt's small Python
    # lacks the `decimal` module it needs.
    return ((latencies[(n - 1) // 2] + latencies[n // 2]) / 2 if n else None,
            100.0 * (sent - received) / sent if sent else None)
