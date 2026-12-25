"""test_push - fire a one-off push through the relay so the
operator can verify the chain is alive without waiting for a
real threshold crossing. Reads every registered token, builds
a basic alert payload, hands it to relay_client.push.

Returns the result per batch so the operator can see who got it
inline. No state change on the daemon side beyond
incrementing the relay's rate counter."""
from __future__ import annotations
import time
from typing import Any
from glintd.rpc.context import open_store
from glintd.apns.recipients import cohorts as token_cohorts
from glintd.apns.relay_client import push as relay_push, router_id


def handle(args: dict[str, Any]) -> dict[str, Any]:
    title = args.get("title") or "Glint test"
    body  = args.get("body")  or "Push delivered through Nakitel relay."
    store = open_store()
    cohorts = token_cohorts(store)
    if not cohorts:
        return {"error": "no push tokens registered yet"}

    results = []
    sent = 0
    for (plat, bid, env), toks in cohorts.items():
        ok, _dead = relay_push(
            tokens=toks,
            platform=plat,
            bundle_id=bid,
            event="test",
            payload={
                "aps": {
                    "alert": {"title": title, "body": body},
                    "sound": "default",
                },
                "glint.router_id": router_id() or "",
            },
            environment=env,
        )
        results.append({
            "platform": plat, "bundle_id": bid, "environment": env,
            "token_count": len(toks), "ok": bool(ok),
        })
        if ok:
            sent += 1
    return {
        "ok": sent > 0,
        "fired_at": int(time.time()),
        "cohorts": results,
    }
