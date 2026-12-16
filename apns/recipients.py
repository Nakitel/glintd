"""Groups registered push tokens into batches the relay can send.

One batch is one relay request, and a request goes to a single APNs
host under a single topic. So the key is (platform, bundle_id,
environment). Leaving the environment out sends sandbox tokens to the
production host: Apple answers BadDeviceToken, the caller prunes a
healthy token, and the phone stops getting alerts until the app is
opened again.
"""
from __future__ import annotations

Cohort = tuple[str, str, str]


def cohorts(store, platforms: tuple[str, ...] = ()) -> dict[Cohort, list[str]]:
    """Tokens by (platform, bundle_id, environment), optionally only
    for the given platforms. Rows from before the environment column
    existed count as production, as everywhere else."""
    sql = ("SELECT token, platform, bundle_id, "
           "COALESCE(environment, 'production') AS environment "
           "FROM push_tokens")
    if platforms:
        sql += f" WHERE platform IN ({','.join('?' for _ in platforms)})"
    out: dict[Cohort, list[str]] = {}
    for r in store.conn.execute(sql, platforms):
        key = (r["platform"], r["bundle_id"], r["environment"])
        out.setdefault(key, []).append(r["token"])
    return out
