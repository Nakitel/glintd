"""Per-SIM cellular signal. Skipped on Wi-Fi-only routers.

Covers the inactive slot too.

Where the numbers are depends on the firmware:

  * up to 4.8, `cellular.network info` carries a `cell_info` object in
    every entry of `networks`, with numbers as strings;
  * 4.10 dropped it there. `cellular.network cell_info`, asked per bus
    and slot, answers with a `signal` list instead;
  * the oldest shape is {"sim1": {...}, "sim2": {...}}.

Emits one series per slot per metric:

    signal.sim1.rsrp_dbm   = -98
    signal.sim1.sinr_db    = 12
    signal.sim2.rssi_dbm   = -101
    ...

We don't try to canonicalise carrier name or band into a numeric
value - those are surfaced by the live-state path, not the history
graph. History is for the four numeric quality indicators.
"""
from __future__ import annotations
import json
import subprocess
import time

NAME = "signal"
INTERVAL_SEC = 30  # signal moves slower than throughput; 2× the system rate


def requires(caps) -> bool:
    return caps.has_modem and caps.sim_slots > 0


def collect(caps) -> dict[str, float]:
    out: dict[str, float] = {}
    for slot, cell in cells().items():
        for key, suffix in (("rsrp", "rsrp_dbm"), ("rsrq", "rsrq_db"),
                            ("sinr", "sinr_db"), ("rssi", "rssi_dbm")):
            if cell[key] is not None:
                out[f"signal.sim{slot}.{suffix}"] = cell[key]
    return out


_INDICATORS = ("rsrp", "rsrq", "sinr", "rssi")


def cells() -> dict[int, dict]:
    """{slot: cell}. A cell has the keys `online` (this slot carries the
    connection), `carrier`, `band` ("B3", "n78"), `tech` ("LTE", "5G")
    and the indicators in `_INDICATORS`; what is not known is None."""
    out: dict[int, dict] = {}
    for slot, n in _entries().items():
        cell = n.get("cell_info")
        if isinstance(cell, dict):
            found = _from_info(cell)
        elif n.get("bus"):
            found = _from_signal(_ubus("cellular.network", "cell_info",
                                       {"bus": n["bus"], "slot": slot}, 2.0))
        else:
            found = _from_info(n)
        found["online"] = _is_online(n)
        found["carrier"] = n.get("carrier") or None
        out[slot] = found
    return out


def online_slot() -> tuple[int, str | None] | None:
    """The SIM that carries the mobile connection and its carrier. None
    while there is no such connection."""
    return next(((slot, n.get("carrier") or None)
                 for slot, n in _entries().items() if _is_online(n)), None)


def _entries() -> dict[int, dict]:
    data = network_info()
    if isinstance(data.get("networks"), list):
        return {_int(n["slot"]): n for n in data["networks"]
                if isinstance(n, dict) and _int(n.get("slot")) is not None}
    return {int(k[3:]): v for k, v in data.items()
            if k.startswith("sim") and isinstance(v, dict) and k[3:].isdigit()}


def _is_online(entry: dict) -> bool:
    # Mudi 7 has no field that says so; an address does.
    ipv4 = entry.get("ipv4")
    return (bool(isinstance(ipv4, dict) and ipv4.get("ip"))
            or str(entry.get("status", "")).lower() in ("online", "connected"))


_info: tuple[float, dict] | None = None


def network_info() -> dict:
    """The modem service's list of SIM slots. Several parts of the
    daemon need it in the same tick and share one answer."""
    global _info
    if _info is None or time.monotonic() - _info[0] >= 5:
        _info = (time.monotonic(), _ubus("cellular.network", "info", {}, 3.0))
    return _info[1]


def selected_slot() -> int | None:
    """The SIM the modem is set to, with or without a connection."""
    return _int(_ubus("cellular.modem", "status", {"bus": "cpu"}, 2.0)
                .get("current_sim_slot"))


def _from_info(cell: dict) -> dict:
    mode = str(cell.get("mode") or "").upper()     # "LTE FDD", "NR5G-NSA"
    is_5g = mode.startswith("NR")
    out = {k: _reading(cell.get(k)) for k in _INDICATORS}
    out["tech"] = "5G" if is_5g else "LTE" if mode.startswith("LTE") else None
    out["band"] = _band(cell.get("band"), is_5g)
    return out


def _from_signal(reply: dict) -> dict:
    carriers = [s for s in reply.get("signal") or [] if isinstance(s, dict)]
    first = carriers[0] if carriers else {}
    out = {k: _reading(first.get(k)) for k in _INDICATORS}
    # 5G in NSA mode comes with an LTE anchor beside it.
    out["tech"] = (None if not carriers else
                   "5G" if any(_is_nr(s) for s in carriers) else "LTE")
    out["band"] = _band(first.get("band"), _is_nr(first))
    return out


def _is_nr(signal: dict) -> bool:
    # LTE channel numbers end at 70655, 5G ones start at 123400.
    return (_int(signal.get("earfcn")) or 0) > 100_000


def _band(raw, is_5g: bool) -> str | None:
    n = _int(raw)
    if n is None:
        return str(raw) if raw else None
    return f"{'n' if is_5g else 'B'}{n}" if n > 0 else None


def _reading(raw) -> float | None:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return None if v <= -32768 else v       # the modem's "no reading"


def _int(raw) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _ubus(obj: str, method: str, args: dict, timeout: float) -> dict:
    try:
        r = subprocess.run(["ubus", "call", obj, method, json.dumps(args)],
                           capture_output=True, text=True, timeout=timeout)
        data = json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
