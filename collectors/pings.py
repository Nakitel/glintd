"""Ping round-trip time per host, and the round of pings that the
`internet` collector takes its latency and packet loss from.

Always available - `ping` is in busybox on every OpenWrt build.
Targets come from /etc/glintd/config.json (default: 1.1.1.1 and
8.8.8.8).

Pinging on the router gives the app a continuous "router has
internet" series even when no client is connected, and powers the
"no internet" notification.

A host that does not answer gets no sample: the gap in the series is
the failure signal.
"""
from __future__ import annotations
import json
import re
import subprocess
import time

NAME = "pings"
INTERVAL_SEC = 15

# Enough to tell 0 / 17 / 33 / 50 % loss over two hosts.
PING_COUNT = 3
# 36 bytes a packet instead of 84. At this rate full-size pings cost
# almost 6 MB of mobile data a day.
PAYLOAD_BYTES = 8

_RTT_RE = re.compile(r"min/avg/max[^=]*=\s*[\d.]+/([\d.]+)/")
# "5 packets transmitted, 3 packets received, 40% packet loss"
_LOSS_RE = re.compile(
    r"(\d+)\s+packets?\s+transmitted,\s+(\d+)\s+(?:packets?\s+)?received",
    re.IGNORECASE)

_last: tuple[float, dict] | None = None


def requires(caps) -> bool:
    return True


def collect(caps) -> dict[str, float]:
    # Dots and colons are stripped from the host to keep the metric's
    # name readable: "1.1.1.1" -> "1_1_1_1".
    return {f"pings.{re.sub(r'[^a-zA-Z0-9]', '_', host)}.rtt_ms": rtt
            for host, (_, _, rtt) in measure().items() if rtt is not None}


def measure() -> dict[str, tuple[int, int, float | None]]:
    """{host: (sent, received, average ms)}.

    Both collectors are due in the same tick, so the second one gets
    the answers of the first. All hosts are pinged at once: the daemon
    waits for this."""
    global _last
    if _last is not None and time.monotonic() - _last[0] < 5:
        return _last[1]
    result = _round()
    _last = (time.monotonic(), result)
    return result


def through(tunnel: str) -> int | None:
    """The middle one of the hosts' times through `tunnel`, None when
    none answers.

    The router's own pings do not follow the rules that send its
    clients into a tunnel, so `measure` always tells the time of the
    direct way."""
    times = sorted(rtt for _, _, rtt in _round("-I", tunnel).values()
                   if rtt is not None)
    return max(1, round(times[len(times) // 2])) if times else None


def _round(*options: str) -> dict[str, tuple[int, int, float | None]]:
    running = []
    for host in _hosts():
        try:
            running.append((host, subprocess.Popen(
                ["ping", "-c", str(PING_COUNT), "-W", "1",
                 "-s", str(PAYLOAD_BYTES), "-q", *options, host],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True)))
        except OSError:
            continue
    result = {}
    for host, p in running:
        try:
            out, _ = p.communicate(timeout=PING_COUNT + 4.0)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            continue
        loss, rtt = _LOSS_RE.search(out), _RTT_RE.search(out)
        if loss:
            result[host] = (int(loss.group(1)), int(loss.group(2)),
                            float(rtt.group(1)) if rtt else None)
    return result


def _hosts() -> list[str]:
    """From /etc/glintd/config.json, else the app's own defaults."""
    try:
        with open("/etc/glintd/config.json") as f:
            hosts = json.load(f).get("ping_hosts", [])
        if isinstance(hosts, list) and hosts:
            return [str(h) for h in hosts]
    except (OSError, ValueError, AttributeError):
        pass
    return ["1.1.1.1", "8.8.8.8"]
