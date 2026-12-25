"""The registered phones, and batches of them the relay can send to.

One batch is one relay request, and a request goes to a single APNs
host under a single topic. So the key is (platform, bundle_id,
environment). Leaving the environment out sends sandbox tokens to the
production host: Apple answers BadDeviceToken, the caller prunes a
healthy token, and the phone stops getting alerts until the app is
opened again.
"""
from __future__ import annotations

Cohort = tuple[str, str, str]


def phones(store, platforms: tuple[str, ...] = ()) -> list[dict]:
    """Everyone who gets alerts, or only the given platforms. Each has
    `disabled_events`, the set of alerts muted there. A Live Activity
    has a token of its own that can only update that activity: it is in
    the list when its platform is asked for. Rows from before the
    environment column existed count as production."""
    sql = ("SELECT token, platform, bundle_id, "
           "COALESCE(environment, 'production') AS environment, "
           "COALESCE(disabled_events, '') AS disabled_events "
           "FROM push_tokens WHERE ")
    sql += (f"platform IN ({','.join('?' for _ in platforms)})" if platforms
            else "platform NOT LIKE '%.liveactivity'")
    return [{**dict(r), "disabled_events": {
                e.strip() for e in r["disabled_events"].split(",") if e.strip()}}
            for r in store.conn.execute(sql, platforms)]


def batches(tokens: list[dict], event: str = "") -> dict[Cohort, list[str]]:
    """Tokens by (platform, bundle_id, environment), without the phones
    that muted `event`."""
    out: dict[Cohort, list[str]] = {}
    for t in tokens:
        if event not in t["disabled_events"]:
            key = (t["platform"], t["bundle_id"], t["environment"])
            out.setdefault(key, []).append(t["token"])
    return out


def cohorts(store, platforms: tuple[str, ...] = ()) -> dict[Cohort, list[str]]:
    return batches(phones(store, platforms))


def forget(store, tokens: list[str], why: str) -> None:
    """Delete tokens Apple or Google has disowned: the app was removed
    or got a new one. Keeping them wastes a delivery on every event."""
    if not tokens:
        return
    try:
        store.conn.execute(
            f"DELETE FROM push_tokens WHERE token IN "
            f"({','.join('?' for _ in tokens)})", tokens)
        print(f"[glintd] pruned {len(tokens)} rejected token(s) after "
              f"{why}", flush=True)
    except Exception as e:
        print(f"[glintd] token prune failed: {e}", flush=True)
