"""Per-tunnel handshake age + transfer counters.

WireGuard is the common case across GL.iNet (every model with the
"VPN client" feature has wgN interfaces). OpenVPN, Tailscale,
ZeroTier are present on a subset; the capability probe records
which binaries are installed and we only run their respective
collectors when the capability is present.

For each *active* WireGuard peer we emit:

    tunnels.wg.<peer-id>.handshake_age_s   - seconds since last
    tunnels.wg.<peer-id>.rx_bytes
    tunnels.wg.<peer-id>.tx_bytes

A tunnel that has never connected (no handshake) doesn't get
sampled - `wg show` doesn't list it. The app's "tunnel down" UI
state already handles that.
"""
from __future__ import annotations
import subprocess
import time

NAME = "tunnels"
INTERVAL_SEC = 30


def requires(caps) -> bool:
    # OpenVPN / Tailscale / ZeroTier are stubbed for now;
    # WireGuard is the only fully-collected tunnel kind today.
    # When their collectors land, expand this gate to `or` them in.
    return caps.has_wireguard


def collect(caps) -> dict[str, float]:
    out: dict[str, float] = {}
    now = int(time.time())
    seen_iface: dict[str, int] = {}
    for p in peers() or ():
        # Multiple peers on a single iface: index them by order
        # of appearance so the metric name is stable across
        # samples (we don't want it to depend on pubkey, which is
        # a 44-char base64 string and noisy in graph legends).
        idx = seen_iface.get(p["interface"], 0)
        seen_iface[p["interface"]] = idx + 1
        prefix = f"tunnels.wg.{p['interface']}-{idx}"
        if p["handshake"]:
            out[f"{prefix}.handshake_age_s"] = float(now - p["handshake"])
        out[f"{prefix}.rx_bytes"] = float(p["rx"])
        out[f"{prefix}.tx_bytes"] = float(p["tx"])
    return out


def peers() -> list[dict] | None:
    """All WireGuard peers in the router's order. `endpoint` is "" for
    one that has not connected to us yet, `handshake` is unix seconds, 0
    for never. None when `wg` failed."""
    try:
        r = subprocess.run(
            ["wg", "show", "all", "dump"],
            capture_output=True, text=True, timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse(r.stdout) if r.returncode == 0 else None


def parse(dump: str) -> list[dict]:
    """`wg show all dump` prepends iface to every line: interface rows
    have 5 cols (iface privkey pubkey listen-port fwmark); peer rows
    have 9 cols (iface pubkey psk endpoint allowed-ips last-hs rx tx
    keepalive)."""
    out = []
    for line in dump.splitlines():
        cols = line.split("\t")
        if len(cols) >= 9 and all(c.isdigit() for c in cols[5:8]):
            out.append({"interface": cols[0],
                        "endpoint": "" if cols[3] == "(none)" else cols[3],
                        "handshake": int(cols[5]),
                        "rx": int(cols[6]), "tx": int(cols[7])})
    return out
