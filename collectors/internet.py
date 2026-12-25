"""Active uplink kind + median ping latency, once per tick.

Feeds the Internet detail card's iface-timeline + connection-
quality strips. Each Glint client that opens the detail card
asks the daemon for the historical window via
`get_internet_history` (RPC); the daemon serves bucketed data
from sqlite without re-probing.

We collect three series:

  * `internet.kind` - integer code for the active uplink type
    at this moment (`_KIND_CODE` below). The kind RPC returns it as
    a string label. The roll-ups keep the most frequent code of a
    bucket: an average of two codes is a third kind.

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
from glintd.collectors import pings, uplink
from glintd.collectors.signal import online_slot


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
# The kind before a VPN tunnel became the default route.
_last_kind = "unknown"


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
    """The kind of link behind the default route. We deliberately
    don't read uci - the kernel routing table is the truth even when
    the user has weird custom routes.

    "cellular_sim1" / "cellular_sim2" when the modem says which SIM is
    in use (lets the client paint per-SIM segments), generic "cellular"
    when it can't tell (older firmware, single-SIM device).
    """
    global _last_kind
    dev = uplink.default_route_dev()
    if not dev:
        return "unknown"
    kind = uplink.kind(dev)
    if not kind:
        return _last_kind       # a tunnel over the same link
    if kind == "cellular":
        kind = _cellular_kind()
    _last_kind = kind
    return kind


def _cellular_kind() -> str:
    global _last_cellular_slot
    slot = _detect_active_sim_slot()
    if slot in (1, 2):
        _last_cellular_slot = slot
    # During a reconnect or a SIM handover the modem drops `ipv4.ip` for
    # a tick or two. The link is still cellular: the last known slot
    # keeps the timeline from showing a third uplink between two
    # stretches of the same SIM.
    slot = _last_cellular_slot
    return f"cellular_sim{slot}" if slot else "cellular"


def _detect_active_sim_slot() -> int:
    """1 or 2 for the SIM in use; 0 when nobody can tell."""
    found = online_slot()
    if found and found[0] in (1, 2):
        return found[0]
    # Builds without the `cellular.network` ubus method: `gl_modem -s
    # status` prints `Slot: N` somewhere in the output.
    try:
        r = subprocess.run(
            ["gl_modem", "-s", "status"],
            capture_output=True, text=True, timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    m = re.search(r"\bSlot\s*[:=]\s*([12])\b", r.stdout, re.IGNORECASE)
    return int(m.group(1)) if m and r.returncode == 0 else 0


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
