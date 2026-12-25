"""CLI entry that ubus shells out to. Parses argv as
`<method> <json-args>` and prints the dispatched result as JSON.

Wired by /etc/glintd/glintd-rpc.sh, which is itself registered in
`/etc/init.d/glintd` via `procd_add_jail_mount` etc. - see
install.sh.

Usage:
    python3 -m glintd.rpc.cli ping '{}'
    python3 -m glintd.rpc.cli get_history '{"metric":"battery.pct","since":1730000000}'
    python3 -m glintd.rpc.cli stream_snapshots '{"client":"<id>"}'   # long-running

The streaming form is intended to be opened via SSH directly
(not through ubus, which is request/response). The Glint app's
CitadelTransport.streamLines pipes stdout back to the dashboard
in real time. Each emitted line is a complete JSON object;
clients split on '\\n'.
"""
from __future__ import annotations
import json
import math
import os
import signal
import sys
import time
from glintd.rpc.server import dispatch
from glintd.rpc.context import open_store

# Cadence for `stream_snapshots`. Daemon polls its own store once
# per `STREAM_INTERVAL_S`, emits a JSON line when anything
# changed, and a heartbeat line every `STREAM_HEARTBEAT_S` even
# without change so the client can detect a stalled stream.
STREAM_INTERVAL_S = 1.0
STREAM_HEARTBEAT_S = 30.0
# After this long a stream ends by itself, and a client that is still
# there opens the next one. That bounds what an abandoned one costs. Not
# for apps before 1.2.9: they open one and leave it at that.
STREAM_LIFETIME_S = 600.0


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"error": "usage: cli <method> [json-args]"}))
        sys.exit(1)
    method = sys.argv[1]
    args_raw = sys.argv[2] if len(sys.argv) >= 3 else "{}"
    try:
        args = json.loads(args_raw) if args_raw.strip() else {}
        if not isinstance(args, dict):
            args = {}
    except ValueError:
        print(json.dumps({"error": "args must be a JSON object"}))
        sys.exit(1)

    if method == "stream_snapshots":
        _run_stream(args)
        return

    result = dispatch(method, args)
    # No pretty-print - ubus relays the bytes verbatim, and the
    # app parses with `json.loads`. Compact saves a few bytes
    # over the SSH channel.
    print(json.dumps(result, separators=(",", ":")))


def _reap_stale_streams(client: str) -> None:
    """Kill the streams this client left behind. An SSH exec channel
    isn't always torn down on the client side: dropbear keeps the
    abandoned reader's channel open, so the writer never sees BrokenPipe
    and lingers (observed 8 python procs at ~27 MB RSS each).

    `client` is the id an app sends with its request. Another phone or
    Mac on the same router has another one, and its stream goes on. Apps
    before 1.2.9 send none and share "". Best-effort: any /proc race
    just skips that pid."""
    me = os.getpid()
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return
    for pid in pids:
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().decode("utf-8", "replace").split("\0")
            if _stream_client(cmd) == client:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _stream_client(cmdline: list[str]) -> str | None:
    """The client id of a stream process, None for any other process."""
    if "glintd.rpc.cli" not in cmdline or "stream_snapshots" not in cmdline:
        return None
    try:
        args = json.loads(cmdline[cmdline.index("stream_snapshots") + 1])
        return str(args.get("client") or "")
    except (IndexError, ValueError, AttributeError):
        return ""


def _run_stream(args: dict) -> None:
    """Stream snapshot deltas as newline-separated JSON until
    stdout closes or STREAM_LIFETIME_S is over. Format per line:

        {"ts": <int>, "samples": {metric: {"ts": ..., "value": ...}}}

    On every poll tick, compare the current snapshot against the
    last one we emitted. If anything changed (any metric's ts
    moved forward), emit a fresh snapshot. If nothing changed but
    STREAM_HEARTBEAT_S has elapsed, emit {"heartbeat": <ts>} so
    the client knows the stream is still alive. Either way,
    stdout is flushed immediately - the SSH pipe is line-buffered
    by default on busybox.
    """
    _reap_stale_streams(str(args.get("client") or ""))
    store = open_store()
    last_signature: tuple = ()
    last_version = None
    rows: dict = {}
    # Monotonic: the clock may be set while the stream runs.
    end = time.monotonic() + (STREAM_LIFETIME_S if args.get("client")
                              else math.inf)
    last_emit = 0.0
    metrics_filter: set | None = None
    if isinstance(args.get("metrics"), list):
        metrics_filter = {str(m) for m in args["metrics"] if m}

    try:
        while time.monotonic() < end:
            now = time.monotonic()
            # Going through the samples every second is most of what
            # this process does; they change a few times a minute.
            version = store.data_version()
            if version != last_version:
                last_version = version
                rows = store.latest_per_metric()
                if metrics_filter is not None:
                    rows = {k: v for k, v in rows.items()
                            if k in metrics_filter}
            signature = tuple(sorted((m, ts) for m, (ts, _v) in rows.items()))

            if signature != last_signature:
                payload = {
                    "ts": max((ts for _m, (ts, _v) in rows.items()), default=0),
                    "samples": {
                        m: {"ts": ts, "value": v}
                        for m, (ts, v) in rows.items()
                    },
                }
                sys.stdout.write(json.dumps(payload, separators=(",", ":")))
                sys.stdout.write("\n")
                sys.stdout.flush()
                last_signature = signature
                last_emit = now
            elif now - last_emit >= STREAM_HEARTBEAT_S:
                sys.stdout.write(json.dumps({"heartbeat": int(time.time())},
                                            separators=(",", ":")))
                sys.stdout.write("\n")
                sys.stdout.flush()
                last_emit = now

            time.sleep(STREAM_INTERVAL_S)
    except (BrokenPipeError, KeyboardInterrupt):
        # SSH channel closed (popover dismissed, app suspended,
        # connection dropped). Exit quietly - the supervising
        # caller is gone; nothing to clean up here.
        os._exit(0)


if __name__ == "__main__":
    main()
