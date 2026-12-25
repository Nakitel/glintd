"""The kernel's default route and the kind of link it goes over. One
place for the alerts, the history and the widgets, so that they agree.

Not a collector itself: `discover()` skips it.
"""
from __future__ import annotations
import os
import subprocess
from glintd.collectors import signal


def default_route_dev() -> str | None:
    """Interface behind the default IPv4 route; "" when there is no
    such route, None when the check itself failed."""
    try:
        r = subprocess.run(
            ["ip", "-4", "route", "show", "default"],
            capture_output=True, text=True, timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    # default via 192.168.50.1 dev eth0 proto static metric 0
    for line in r.stdout.splitlines():
        parts = line.split()
        if "dev" in parts[:-1]:
            return parts[parts.index("dev") + 1]
    return ""


# Interface names by the kind of link. The dialled ones carry the name
# of what they were dialled for: `pppoe-wan`, `3g-modem`.
_PREFIXES = (
    ("cellular", ("rmnet", "wwan", "qmi", "modem", "3g-", "4g-")),
    ("tethering", ("rndis",)),
    ("ethernet", ("eth", "wan", "lan", "pppoe-", "pptp-", "l2tp-")),
    # `apcli0`, `apclix0`, `ra0`, `rax0` are MediaTek's Wi-Fi.
    ("wifi", ("wlan", "wifi", "sta", "apcli", "ra", "ath", "phy")),
)


def may_be(dev: str) -> bool:
    """Whether an interface of this name can be one."""
    return "tether" in dev or dev.lower().startswith(
        ("usb", *(p for _, prefixes in _PREFIXES for p in prefixes)))


def kind(dev: str) -> str:
    """"ethernet", "wifi", "cellular" or "tethering"; "" for anything
    that is not a link to the outside, such as a VPN tunnel."""
    name = dev.lower()
    if name.startswith("usb"):
        # Mudi 7's own modem shows up under such a name for a moment
        # when it reconnects. A phone on a cable has a USB driver.
        modem = not _usb_driver(dev) and signal.online_slot() is not None
        return "cellular" if modem else "tethering"
    for what, prefixes in _PREFIXES:
        if name.startswith(prefixes):
            # An iPhone on a cable is one more `eth`.
            if what == "ethernet" and _usb_driver(dev) in ("ipheth", "rndis_host"):
                return "tethering"
            return what
    return "tethering" if "tether" in name else ""


SYS_NET = "/sys/class/net"


def _usb_driver(dev: str) -> str:
    base = f"{SYS_NET}/{dev}/device"
    try:
        if "/usb" not in os.path.realpath(base):
            return ""
        return os.path.basename(os.readlink(f"{base}/driver"))
    except OSError:
        return ""
