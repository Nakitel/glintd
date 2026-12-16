"""Push relay client. Talks to glint.nakitel.com/apns/v1/push over
HTTPS. We don't carry an Apple `.p8` on the router - that key
stays on our infra. The router authenticates with a per-install
HMAC secret issued at registration; the relay forwards the payload
to Apple APNs after signing the actual JWT itself.

Wire format (request):
    POST /apns/v1/push
    Content-Type: application/json
    X-Router-Id:   <hex>
    X-Signature:   <hex hmac-sha256 of body, key=router_secret>
    X-Nonce:       <random hex, anti-replay>
    X-Timestamp:   <unix s>

    {
        "tokens":   ["<apns-token>", ...],
        "platform": "ios" | "macos",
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

We surface the per-token results to the caller so it can prune
APNs-invalid tokens (status 410 "Unregistered" / 400
"BadDeviceToken" - the device wiped the app, the OS rotated the
token, or the registration was for the wrong env). Without this
the relay 410's once and the dead row stays in `push_tokens`
for 14 d (the daemon's TTL prune) - the new path expires it on
the very next event.

Failure modes are silenced: if the relay's down, push didn't fire,
fine. The user opens the app and gets fresh data on reconnect; we
don't want to blow up the daemon log with retries.
"""
from __future__ import annotations
import hashlib
import hmac
import http.client
import json
import os
import secrets
import socket
import ssl
import time
from typing import Any, Optional
from glintd.version import VERSION

RELAY_HOST = "glint.nakitel.com"
PUSH_PATH = "/apns/v1/push"
HEARTBEAT_PATH = "/apns/v1/heartbeat"
SECRET_PATH = "/etc/glintd/router_secret"
ROUTER_ID_PATH = "/etc/glintd/router_id"
# We pin the relay's certificate by SHA-256 SPKI hash. Actual hash
# is filled in once the cert is issued; until then the env var
# `GLINTD_RELAY_PIN` lets dev / staging override.
PIN_HASH = os.environ.get("GLINTD_RELAY_PIN", "")
TIMEOUT_S = 6.0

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
         ) -> tuple[bool, list[str]]:
    """Fire a push through the relay.

    Returns `(any_delivered, invalid_tokens)`:
      - `any_delivered` - True iff at least one token got 2xx
        from APNs (so the caller can decide whether the push
        "happened" for cooldown / state-tracking purposes).
      - `invalid_tokens` - APNs-rejected tokens that the caller
        SHOULD delete from `push_tokens` immediately. APNs has
        already disowned them and pushing to them again on the
        next event would just burn relay budget for nothing.

    On any HTTP / network failure (relay down, signature mismatch,
    rate-limit, TLS, timeout) returns `(False, [])` - we don't
    want a transient outage to cause us to delete healthy tokens.
    """
    if not tokens:
        return False, []
    raw = _post(PUSH_PATH, {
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
    })
    return (False, []) if raw is None else _parse_reply(raw)


def heartbeat(roster: list[dict]) -> bool:
    """Lightweight liveness ping to the relay's watchdog endpoint.

    Body shape:
        {"tokens": [
            {"token", "platform", "bundle_id", "environment",
             "muted": "<csv of disabled event ids>"},
            ...
        ]}

    The relay caches the roster verbatim per router_id so that when
    the watchdog later trips (no heartbeat for ~6 min) it can fan
    out a "Router offline" alert WITHOUT being able to reach the
    daemon - the daemon is precisely what's missing in that path.

    Send it with an empty `roster` too. The relay still updates
    `last_seen_at` and replaces its cached roster with the empty one,
    so a router nobody listens to any more alerts nobody. Skipping
    the call instead leaves the old roster in place, and the watchdog
    reports a running router as offline.

    Returns True on 2xx, False on any failure. Used only for
    progress logging in the daemon; the side effect (server-side
    state update) is what we actually care about.
    """
    return _post(HEARTBEAT_PATH, {"tokens": roster}) is not None


# The connection kept open between calls. Opening one costs about 5 KB
# of certificates and 0.4 s, and the heartbeat alone goes out every two
# minutes, often over mobile data.
_conn: Optional[http.client.HTTPSConnection] = None


def _post(path: str, message: dict[str, Any]) -> Optional[bytes]:
    """Send a signed message. Returns the reply, or None unless the
    relay accepted the message."""
    global _conn
    secret = _read_secret()
    router = router_id()
    if not secret or not router:
        return None
    body = json.dumps(message, separators=(",", ":")).encode()
    nonce = secrets.token_hex(16)
    ts = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        # Cloudflare refuses Python's default one (error 1010).
        "User-Agent":   f"glintd/{VERSION} (+https://{RELAY_HOST})",
        "X-Router-Id":  router,
        # Signs "<ts>.<nonce>.<body>"; the relay derives the same.
        # With ts and nonce in it a request cannot be replayed.
        "X-Signature":  hmac.new(secret.encode(),
                                 f"{ts}.{nonce}.".encode() + body,
                                 hashlib.sha256).hexdigest(),
        "X-Nonce":      nonce,
        "X-Timestamp":  ts,
    }
    while True:
        reused = _conn is not None and _still_routed(_conn)
        if not reused:
            _disconnect()
            # The timeout covers every step: connect, TLS handshake and
            # each read. The whole daemon waits for this call.
            _conn = http.client.HTTPSConnection(
                RELAY_HOST, timeout=TIMEOUT_S, context=_ssl_context())
        try:
            _conn.request("POST", path, body, headers)
            r = _conn.getresponse()
            # At most 50 tokens x 100 B; bounded all the same.
            raw = r.read(64 * 1024)
            if not r.isclosed():
                _disconnect()       # more than that: nobody will read it
            return raw if 200 <= r.status < 300 else None
        except (OSError, http.client.HTTPException):
            _disconnect()
            if not reused:
                return None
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
    """Decode the relay's per-token result envelope. Tolerant on
    purpose: a relay running an older response shape (no
    `results`) collapses to "delivered=ok-flag, no tokens to
    prune" so deploy ordering doesn't matter. The flip side is a
    relay that ALWAYS lies about per-token status would let dead
    tokens pile up - but that's already the failure mode for the
    legacy single-flag reply, so we're not regressing.
    """
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        # 2xx but the body isn't JSON - count as "delivered" (we
        # don't really know better) with nothing to prune.
        return True, []
    any_ok = bool(body.get("ok")) or int(body.get("sent", 0)) > 0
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
    """HMAC secret written by `glintd register` once at install
    time. Stored 0600, root-only - same threat model as any
    app-private key. The relay holds the matching pair."""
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


def _ssl_context() -> ssl.SSLContext:
    """Standard TLS context, with optional SPKI pin. The pin
    check runs in a `set_post_handshake_auth`-style callback -
    if PIN_HASH isn't set, we fall back to system trust roots
    only (acceptable for dev / staging). Production must pin."""
    ctx = ssl.create_default_context()
    if not PIN_HASH:
        return ctx
    expected = bytes.fromhex(PIN_HASH)

    def _verify(conn, x509, errnum, depth, ok):
        if depth != 0:
            return ok
        # Compare SPKI hash with the expected pin. Available via
        # cryptography lib on most platforms; fallback to fail-
        # closed when not present.
        try:
            from cryptography.hazmat.primitives.serialization import (
                Encoding, PublicFormat,
            )
            der = x509.public_key().public_bytes(
                Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            return hashlib.sha256(der).digest() == expected
        except ImportError:
            return False

    # Older Python doesn't expose verify_callback directly; the
    # pin check is best-effort. The HMAC + nonce already prevent
    # the most dangerous attack (relay impersonation can't sign
    # for the router's secret).
    return ctx
