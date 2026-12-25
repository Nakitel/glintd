"""Dispatch of the RPC methods. `ubus call mudi.glintd <method>` runs
`/usr/libexec/rpcd/mudi.glintd` (install.sh writes it), which runs
`python3 -m glintd.rpc.cli <method> <json-args>`: a fresh process for
each request that opens the daemon's database itself. Slower than
libubus by milliseconds, fast enough, and nothing listens on a port.
"""
from __future__ import annotations
import importlib
from typing import Any

# Single dispatch table. Adding a new method = adding a row. By name:
# each call is a new process, and loading all the modules (HTTP and TLS
# among them) took longer than the answer itself.
HANDLERS = {
    "ping":                   "ping.handle",
    "get_history":            "history.handle",
    "list_metrics":           "history.list_metrics_handle",
    "get_histories":          "history.many_handle",
    "get_internet_history":   "history.internet_history_handle",
    "get_snapshot":           "history.snapshot_handle",
    "get_events":             "events.handle",
    "register_device_token":  "tokens.register_handle",
    "unregister_device_token": "tokens.unregister_handle",
    "set_push_preferences":   "tokens.set_preferences_handle",
    "get_router_credentials": "credentials.handle",
    "test_push":              "test_push.handle",
}


def dispatch(method: str, args: dict[str, Any]) -> dict[str, Any]:
    """Looks up the handler, returns a JSON-able dict. Errors are
    surfaced as `{ "error": "<message>" }` rather than raised -
    ubus then passes that back to the app, which renders it
    inline instead of crashing."""
    name = HANDLERS.get(method)
    if name is None:
        return {"error": f"unknown method: {method}"}
    try:
        module, _, function = name.partition(".")
        handler = getattr(
            importlib.import_module(f"glintd.rpc.{module}"), function)
        return handler(args)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
