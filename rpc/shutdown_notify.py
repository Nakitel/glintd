"""One-shot push that fires when the daemon's init script invokes
its `stop_service` hook (clean shutdown, reboot, or
`service glintd stop`). Best-effort - if the network's already
torn down by the time procd reaches this, the relay POST times
out and we exit silently.

Intentionally NOT routed through the live threshold engine
because that runs inside the daemon's main loop, which is
already being torn down here. Standalone module so a fresh
Python process can do the work without competing for resources
or stale state.
"""
from __future__ import annotations
import sys
from glintd.rpc.context import open_store
from glintd.apns.recipients import batches, phones
from glintd.apns.relay_client import push as relay_push, router_id

EVENT = "router.shutting_down"


def main() -> int:
    try:
        store = open_store()
        # The same hook runs for a reboot and when only the service is
        # stopped, so the journal line names both.
        store.add_event(EVENT, "Going offline",
                        "The router or its Glint service is stopping.")
        cohorts = batches(phones(store), EVENT)
    except Exception:
        return 0
    payload = {
        "aps": {
            "alert": {
                "title": "Router shutting down",
                "body":  "Glint companion is going offline.",
            },
            "sound": "default",
        },
        "glint.target": "dashboard",
        "glint.router_id": router_id() or "",
    }
    for (plat, bid, env), toks in cohorts.items():
        try:
            relay_push(tokens=toks, platform=plat, bundle_id=bid,
                       event=EVENT, payload=payload, environment=env)
        except Exception:
            # Best-effort - if relay is unreachable we just exit.
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
