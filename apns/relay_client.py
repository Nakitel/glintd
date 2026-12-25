"""Push relay client. Talks to glint.nakitel.com/apns/v1/ over HTTPS.
We don't carry an Apple `.p8` on the router - that key stays on our
infra. The router authenticates with a per-install HMAC secret; the
relay forwards the payload to Apple or Google.

Wire format (request):
    POST /apns/v1/push
    Content-Type: application/json
    X-Router-Id:   <hex>
    X-Signature:   <hex hmac-sha256 of "<ts>.<nonce>.<body>",
                    key=router_secret>
    X-Nonce:       <random hex, anti-replay>
    X-Timestamp:   <unix s>

    {
        "tokens":   ["<apns-or-fcm-token>", ...],
        "platform": "ios" | "macos" | "android" | "ios.liveactivity",
        "bundle_id": "com.nakitel.glint*" or "com.nakitel.glint.ios*",
        "event":    "<eventId>",     # see apns/thresholds.py
        "payload":  { ... }          # APNs aps + ContentState
    }

Reply (200):
    {
        "ok":      true,
        "sent":    <int>,            # delivered (2xx from APNs)
        "total":   <int>,            # total tokens we POSTed for
        "results": [                 # per-token outcome
            {"token": "...", "status": 200},
            {"token": "...", "status": 410, "reason": "Unregistered"},
            ...
        ]
    }

Reply (4xx): JSON with `{"error": "..."}` or plain text.

The app enrolls the router with the relay when it turns notifications
on. If the relay does not know the router all the same (that request
failed, or the relay lost its list), this module enrolls it.
"""
from __future__ import annotations
import hashlib
import hmac
import http.client
import json
import secrets
import socket
import ssl
import time
from typing import Any, Optional
from glintd.version import VERSION

RELAY_HOST = "glint.nakitel.com"
PUSH_PATH = "/apns/v1/push"
HEARTBEAT_PATH = "/apns/v1/heartbeat"
ENROLL_PATH = "/apns/v1/enroll"
SECRET_PATH = "/etc/glintd/router_secret"
ROUTER_ID_PATH = "/etc/glintd/router_id"
TIMEOUT_S = 6.0

# What the relay answers a router it does not know (main.go).
NOT_ENROLLED = b"router not enrolled"
# Its answers to a request it has had already, and to one whose clock is
# more than 5 min off, as after a start without internet.
REPLAYED = b"replay"
STALE = b"stale timestamp"
ENROLL_EVERY_S = 3600

# The relay did not take the message, or never saw it: overloaded, being
# restarted, or cut off from Cloudflare (the 52x and 530).
NOT_TAKEN = {429, 500, 502, 503, 521, 522, 523, 530}

# APNs status codes that prove the token will never deliver again.
# Source: developer.apple.com/documentation/usernotifications/handling_notification_responses_from_apns.
# 410 + "Unregistered"   → device deleted the app or APNs rotated.
# 400 + "BadDeviceToken" → token malformed or wrong env (sandbox
#                          vs production - happens once when an
#                          install moves between TestFlight and
#                          App Store builds).
# We DON'T treat 403 ("BadCollapseId" / "TopicDisallowed" / etc.)
# as terminal: those are payload-shape problems we'd rather fix
# in code than punish the token for. Same with 429 / 5xx, which
# are transient.
INVALID_TOKEN_STATUSES = {410}
INVALID_TOKEN_REASONS = {"Unregistered", "BadDeviceToken"}


def push(tokens: list[str], platform: str, bundle_id: str,
         event: str, payload: dict[str, Any],
         environment: str = "production",
         ticket: Optional[dict[str, str]] = None,
         ) -> tuple[Optional[bool], list[str]]:
    """Fire a push through the relay.

    `ticket` is for a message that is worth a second try: an empty dict
    the caller keeps with it and passes every time.

    Returns `(delivered, invalid_tokens)`:
      - `delivered` - True when at least one phone's service took it.
        None when it is worth sending again: the relay did not take it,
        or gave no answer. With its `ticket` the second copy is refused
        if the first one did arrive. False for anything else.
      - `invalid_tokens` - tokens the caller should delete, see
        `recipients.forget`. Empty after any network failure: an outage
        must not cost us healthy tokens.
    """
    if not tokens:
        return False, []
    status, raw = _post(PUSH_PATH, {
        "tokens":      tokens,
        "platform":    platform,
        "bundle_id":   bundle_id,
        "event":       event,
        "payload":     payload,
        # Tells the relay which APNs host to hit:
        # "production" -> api.push.apple.com,
        # "development" -> api.sandbox.push.apple.com.
        # Same-cohort tokens MUST all share an environment;
        # callers batch by env before calling push().
        "environment": environment,
    }, ticket)
    if 200 <= status < 300:
        return _parse_reply(raw)
    again = (status in NOT_TAKEN or status in (UNREACHED, UNSURE)
             or (status == 401 and STALE in raw))
    return (None if again else False), []


def heartbeat(roster: list[dict]) -> bool:
    """Lightweight liveness ping to the relay's watchdog endpoint.

    Body shape:
        {"tokens": [
            {"token", "platform", "bundle_id", "environment",
             "muted": "<csv of disabled event ids>"},
            ...
        ]}

    The relay keeps the roster per router, so that it can send a "Router
    offline" alert when the heartbeats stop.

    Send it with an empty `roster` too. The relay still updates
    `last_seen_at` and replaces its cached roster with the empty one,
    so a router nobody listens to any more alerts nobody. Skipping
    the call instead leaves the old roster in place, and the watchdog
    reports a running router as offline.

    A router the relay does not know has nothing to clear there. With
    nobody to alert it stays unknown, and asks again in an hour.

    Returns True when there is nothing wrong.
    """
    if not roster and _unknown_since is not None \
            and time.monotonic() - _unknown_since < ENROLL_EVERY_S:
        return True
    status, raw = _post(HEARTBEAT_PATH, {"tokens": roster})
    return 200 <= status < 300 or (not roster and NOT_ENROLLED in raw)


# The connection kept open between calls. Opening one costs about 5 KB
# of certificates and 0.4 s, and the heartbeat alone goes out every two
# minutes, often over mobile data.
_conn: Optional[http.client.HTTPSConnection] = None
# When the relay last said that it does not know this router, and when
# we last tried to change that.
_unknown_since: Optional[float] = None
_enrolled_at: Optional[float] = None

# In place of an HTTP status.
UNREACHED = 0       # there was no connection: nothing was sent
UNSURE = -1         # sent, but no reply came

# The relay takes a request for 5 min.
TICKET_GOOD_S = 240


def _post(path: str, message: dict[str, Any],
          ticket: Optional[dict[str, str]] = None) -> tuple[int, bytes]:
    """Send a signed message. Returns the HTTP status and the reply."""
    global _unknown_since
    secret = _read_secret()
    router = router_id()
    if not secret or not router:
        return 401, b"no credentials"
    body = json.dumps(message, separators=(",", ":")).encode()
    signature = ticket or _signature(router, secret, body)
    if abs(time.time() - int(signature["X-Timestamp"])) > TICKET_GOOD_S:
        signature = _signature(router, secret, body)
    status, raw = _send(path, body, signature)
    if ticket is not None and status != UNREACHED:
        # An answer settles it, whatever it says.
        ticket.clear()
        if status == UNSURE:
            ticket.update(signature)
    if status == 401 and REPLAYED in raw:
        return 200, b""             # the first copy did arrive
    if status != 401 or NOT_ENROLLED not in raw:
        if 200 <= status < 300:
            _unknown_since = None
        return status, raw
    _unknown_since = time.monotonic()
    if message["tokens"] and _enroll(router, secret):
        _unknown_since = None
        status, raw = _send(path, body, _signature(router, secret, body))
    return status, raw


def _signature(router: str, secret: str, body: bytes) -> dict[str, str]:
    # With the time and a random number in it a request cannot be sent
    # a second time by whoever recorded it.
    nonce, ts = secrets.token_hex(16), str(int(time.time()))
    return {
        "X-Router-Id": router,
        "X-Signature": hmac.new(secret.encode(),
                                f"{ts}.{nonce}.".encode() + body,
                                hashlib.sha256).hexdigest(),
        "X-Nonce":     nonce,
        "X-Timestamp": ts,
    }


def _enroll(router: str, secret: str) -> bool:
    global _enrolled_at
    now = time.monotonic()
    if _enrolled_at is not None and now - _enrolled_at < ENROLL_EVERY_S:
        return False
    _enrolled_at = now
    status, _ = _send(ENROLL_PATH, json.dumps(
        {"router_id": router, "router_secret": secret}).encode(), {})
    # 409: the relay has another secret for this id.
    print(f"[glintd] enrolling with the relay: "
          f"{'ok' if status == 200 else status}", flush=True)
    return status == 200


def _send(path: str, body: bytes, signature: dict[str, str]
          ) -> tuple[int, bytes]:
    global _conn
    headers = {
        "Content-Type": "application/json",
        # Cloudflare refuses Python's default one (error 1010).
        "User-Agent":   f"glintd/{VERSION} (+https://{RELAY_HOST})",
        **signature,
    }
    sent = False
    while True:
        reused = _conn is not None and _still_routed(_conn)
        try:
            if not reused:
                _disconnect()
                # The timeout covers every step: connect, TLS handshake
                # and each read. The whole daemon waits for this call.
                _conn = http.client.HTTPSConnection(
                    RELAY_HOST, timeout=TIMEOUT_S,
                    context=ssl.create_default_context())
                _conn.connect()
            sent = True
            _conn.request("POST", path, body, headers)
            r = _conn.getresponse()
            # At most 50 tokens x 100 B; bounded all the same.
            raw = r.read(64 * 1024)
            if not r.isclosed():
                _disconnect()       # more than that: nobody will read it
            return r.status, raw
        except (OSError, http.client.HTTPException):
            _disconnect()
            if not reused:
                return (UNSURE if sent else UNREACHED), b""
            # The other end may have dropped the idle connection: once
            # more over a new one. If the message did arrive the first
            # time, the relay knows its nonce and refuses the copy.


def _disconnect() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None


def _still_routed(conn: http.client.HTTPSConnection) -> bool:
    """False once the router went over to another SIM or uplink. The
    old connection is dead then, but would only show it by a timeout."""
    if conn.sock is None:
        return False
    try:
        with socket.socket(conn.sock.family, socket.SOCK_DGRAM) as s:
            s.connect(conn.sock.getpeername())      # sends nothing
            return s.getsockname()[0] == conn.sock.getsockname()[0]
    except OSError:
        return False


def _parse_reply(raw: bytes) -> tuple[bool, list[str]]:
    """Decode the relay's per-token results. Tolerant on purpose: a
    relay with an older response shape (no `results`) counts as
    delivered, with no tokens to prune."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        # 2xx but the body isn't JSON - count as "delivered" (we
        # don't really know better) with nothing to prune.
        return True, []
    any_ok = int(body.get("sent", 1 if body.get("ok") else 0)) > 0
    invalid: list[str] = []
    for r in body.get("results") or []:
        if not isinstance(r, dict):
            continue
        tok = r.get("token")
        if not isinstance(tok, str) or not tok:
            continue
        status = r.get("status")
        reason = r.get("reason") or ""
        if (isinstance(status, int) and status in INVALID_TOKEN_STATUSES) \
                or reason in INVALID_TOKEN_REASONS:
            invalid.append(tok)
    return any_ok, invalid


def _read_secret() -> Optional[str]:
    """HMAC secret written by install.sh once at install time, 0600,
    root-only. The relay holds the matching pair."""
    try:
        with open(SECRET_PATH) as f:
            return f.read().strip()
    except OSError:
        return None


def router_id() -> Optional[str]:
    try:
        with open(ROUTER_ID_PATH) as f:
            return f.read().strip()
    except OSError:
        return None
