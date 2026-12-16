"""get_events(limit=200) - the event journal, newest first.

    {"events": [{"id": 12, "ts": 1797407933, "event": "sim.switched",
                 "title": "SIM switched", "body": "..."}]}
"""
from __future__ import annotations
from typing import Any
from glintd.rpc.context import open_store
from glintd.storage.store import EVENTS_KEEP


def handle(args: dict[str, Any]) -> dict[str, Any]:
    try:
        limit = int(args.get("limit") or 200)
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, EVENTS_KEEP))
    return {"events": open_store().recent_events(limit)}
