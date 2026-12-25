"""Storage facade. Single SQLite file, tiered ring tables.

The daemon writes only to the hot tier. A `roll()` task -
scheduled by the main loop every 60 s - promotes hot rows older
than 1 h into warm, and warm rows older than 6 h into cool. After
each roll, expired rows are trimmed:

    hot:  samples older than 1 h        → deleted (already in warm)
    warm: samples older than 6 h        → deleted (already in cool)
    cool: samples older than 24 h       → deleted (retention floor)

Aggregation is plain SQL. Each warm row holds (min, avg, max) over
the four 15 s hot samples it covers; each cool row holds (min,
avg, max) over the five 1 m warm rows it covers. Min/max preserve
spike events that a pure mean would smooth out.
"""
from __future__ import annotations
import math
import os
import sqlite3
import sys
import time
from typing import Optional

# Tier definitions. (resolution_seconds, retention_seconds).
# The daemon's roll task uses these to decide what to promote/expire.
HOT_RES_S, HOT_KEEP_S   = 15,  60 * 60       # 1 h
WARM_RES_S, WARM_KEEP_S = 60,  6 * 3600       # 6 h
COOL_RES_S, COOL_KEEP_S = 300, 24 * 3600      # 24 h

# In RAM. Only root can write to /var/run, unlike /tmp, where any
# process could put a database of its own before the daemon starts.
DB_PATH = "/var/run/glintd/glintd.db"
# The copy of it on flash, for the next boot.
SNAPSHOT_PATH = "/etc/glintd/state.db"

# Rows kept in the event journal and in the list of known devices.
EVENTS_KEEP = 500
# Of them for the devices that joined: whoever is near the router can
# make up as many of those as they like.
CLIENT_EVENTS_KEEP = 200
CLIENTS_KEEP = 1000


def restore(path: str, snapshot: str, schema_path: str) -> bool:
    """The live database is gone after a reboot: make it again from the
    copy on flash. For whoever comes first, the daemon or a request of
    the app. An app that registers its phone does not wait for the
    daemon, and must not do it in an empty database.

    Returns whether it was made here."""
    if os.path.exists(path) or not os.path.isfile(snapshot):
        return False
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    import shutil                   # slow to load, needed once a boot
    tmp = f"{path}.{os.getpid()}"
    try:
        shutil.copyfile(snapshot, tmp)
        away = max(0, int(time.time() - os.path.getmtime(snapshot)))
        copy = Store(tmp, schema_path)
        try:
            # Tells a database that no daemon of this boot has used yet.
            copy.conn.execute("DELETE FROM meta WHERE key = 'boot_ts'")
            # Early versions did not note which of Apple's two servers a
            # token belongs to.
            copy.conn.execute("DELETE FROM push_tokens WHERE "
                              "environment IS NULL AND platform != 'android'")
            # No phone could register while the router was off.
            copy.conn.execute(
                "UPDATE push_tokens SET registered = registered + ?", (away,))
        finally:
            copy.conn.close()       # folds the WAL in
        os.link(tmp, path)          # fails when somebody was quicker
        return True
    except FileExistsError:
        return False
    except (OSError, sqlite3.Error) as e:
        # Not on stdout: that is the answer to the app.
        print(f"[glintd] snapshot restore failed: {e}",
              file=sys.stderr, flush=True)
        return False
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(tmp + suffix)
            except OSError:
                pass


class Store:
    def __init__(self, path: str, schema_path: str):
        self.path = path
        # {table: end of the last bucket promoted into it}
        self._promoted: dict[str, int] = {}
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with open(schema_path) as f:
            self.conn.executescript(f.read())
        # The DB lives on tmpfs, so the WAL is RAM too. The
        # default autocheckpoint (1000 pages ≈ 4 MB) let the WAL grow
        # larger than the main DB itself (observed 4.3 MB WAL vs 3 MB
        # DB), doubling the daemon's RAM footprint for the same data.
        # Checkpoint more eagerly - 256 pages ≈ 1 MB - to fold the WAL
        # back into the main file. `journal_size_limit` then truncates
        # the WAL file back down after each checkpoint (without it the
        # file stays allocated at its high-water mark and the RAM is
        # never reclaimed). Negligible cost on tmpfs (no real fsync).
        self.conn.execute("PRAGMA wal_autocheckpoint=256")
        self.conn.execute("PRAGMA journal_size_limit=1048576")
        # Idempotent column adds for tables that pre-date these
        # fields. Older `push_tokens` rows lack `disabled_events` /
        # `environment`; ALTER TABLE ADD COLUMN is the canonical
        # sqlite migration. `environment` shipped in the code paths
        # (register/heartbeat/shutdown) from 0.5.7 but was never
        # added to the schema or migrated, so every daemon was
        # logging `no such column: environment` each cycle until
        # this line landed.
        self._add_column_if_missing("push_tokens", "disabled_events", "TEXT")
        self._add_column_if_missing("push_tokens", "environment", "TEXT")
        # Written by 1.1.4 and older, see rpc/tokens.py.
        self.conn.execute(
            "UPDATE push_tokens SET platform = 'android' "
            "WHERE platform = 'fcm'")

    def _add_column_if_missing(self, table: str, column: str,
                               type_decl: str) -> None:
        cur = self.conn.execute(f"PRAGMA table_info({table})")
        existing = {r["name"] for r in cur}
        if column not in existing:
            self.conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {type_decl}")

    # ---- writes ----

    def write_hot(self, samples: dict[str, float], ts: Optional[int] = None) -> None:
        """Insert a batch of samples into the hot tier.

        Uses the raw second-resolution wall-clock ts. We used to
        quantise to a 15 s grid here, but that lost samples when a
        slow probe (pings, 2 s) shifted the throughput collector's
        firing times into a 13 s / 17 s alternation - pairs of
        consecutive ticks landed in the same 15 s bucket and
        INSERT OR REPLACE merged them, halving effective cadence.
        Storing raw ts keeps every tick. Rollup math only needs
        integer arithmetic on `ts // bucket_s * bucket_s` and
        works the same on un-quantised values."""
        if not samples:
            return
        if ts is None:
            ts = int(time.time())
        # Drop non-finite values at the door. A collector occasionally
        # emits NaN/inf (e.g. battery probe `float("nan")` when the mcu
        # returns a JSON `NaN` token, or a divide-by-zero edge). SQLite
        # has no NaN: a stored NaN reads back inconsistently (IS NULL is
        # false but AVG() folds it to NULL), so a single NaN sample
        # poisons the warm aggregate, makes the warm->cool rollup hit
        # `NOT NULL samples_cool.avg_v`, and - because the rollup throws
        # before trim - freezes tier trimming entirely (tables then grow
        # unbounded). Keeping the bad value out of the hot tier is the
        # root-cause fix; `roll()` decoupling below is the safety net.
        rows = []
        for name, v in samples.items():
            fv = float(v)
            if math.isfinite(fv):
                rows.append((name, ts, fv))
            else:
                print(f"[glintd] dropped non-finite sample "
                      f"{name}={v!r}", flush=True)
        if not rows:
            return
        self.conn.executemany(
            "INSERT OR REPLACE INTO samples_hot(metric, ts, value) "
            "VALUES (?, ?, ?)",
            rows,
        )

    # ---- rollup ----

    def roll(self) -> None:
        """Promote eligible rows hot→warm and warm→cool, then
        expire stale rows. Running it twice in the same minute changes
        nothing."""
        now = int(time.time())
        # Trimming must not depend on promoting: a row that cannot be
        # aggregated would otherwise let the tables grow without bound.
        try:
            self._promote("samples_hot", "samples_warm", WARM_RES_S,
                          "MIN(value), AVG(value), MAX(value)", now)
            self._promote("samples_warm", "samples_cool", COOL_RES_S,
                          "MIN(min_v), AVG(avg_v), MAX(max_v)", now)
        except Exception as e:
            print(f"[glintd] roll promote failed (trim still runs): {e}",
                  flush=True)

        # Trim expired rows - ALWAYS, even if promote failed above. We
        # keep one bucket past the retention window so the app's
        # "request last N seconds" queries never see the boundary tear
        # off a fresh sample.
        self.conn.execute(
            "DELETE FROM samples_hot  WHERE ts < ?", (now - HOT_KEEP_S,))
        self.conn.execute(
            "DELETE FROM samples_warm WHERE ts < ?", (now - WARM_KEEP_S,))
        self.conn.execute(
            "DELETE FROM samples_cool WHERE ts < ?", (now - COOL_KEEP_S,))

    def _promote(self, source: str, target: str, bucket: int,
                 columns: str, now: int) -> None:
        """Aggregate the buckets of `source` that closed since the last
        time. Never a bucket twice: by the time its rows expire one by
        one, a second pass would replace the full aggregate with that
        of the last row left."""
        end = (now - bucket) // bucket * bucket
        start = self._promoted.get(target)
        if start is None or start > end:
            # First time, or the clock was set back.
            last = self.conn.execute(
                f"SELECT MAX(ts) AS ts FROM {target} WHERE ts < ?",
                (end,)).fetchone()["ts"]
            start = 0 if last is None else last + bucket
        if start < end:
            # HAVING: AVG is NULL if an older daemon stored a NaN.
            self.conn.execute(f"""
                INSERT OR REPLACE INTO {target}(metric, ts, min_v, avg_v, max_v)
                SELECT metric, ts / {bucket} * {bucket} AS bucket_ts, {columns}
                FROM {source}
                WHERE ts >= ? AND ts < ?
                GROUP BY metric, bucket_ts
                HAVING {columns.split(", ")[1]} IS NOT NULL
            """, (start, end))
            value = "value" if source == "samples_hot" else "avg_v"
            # The kind of uplink is a code: the average of Ethernet and
            # SIM 1 would be a third kind. The most frequent one instead.
            # SQLite takes `code` from the row that has the MAX.
            self.conn.execute(f"""
                INSERT OR REPLACE INTO {target}(metric, ts, min_v, avg_v, max_v)
                SELECT metric, bucket_ts, code, code, code FROM (
                    SELECT metric, bucket_ts, code, MAX(n) FROM (
                        SELECT metric, ts / {bucket} * {bucket} AS bucket_ts,
                               ROUND({value}) AS code, COUNT(*) AS n
                        FROM {source}
                        WHERE metric = 'internet.kind' AND ts >= ? AND ts < ?
                        GROUP BY bucket_ts, code)
                    GROUP BY bucket_ts)
            """, (start, end))
        self._promoted[target] = end

    # ---- reads ----

    def query(self, metric: str, since: int,
              tier: str = "auto") -> list[dict]:
        """Return rows for (metric, ts ≥ since), oldest first.

        tier: "hot" / "warm" / "cool" / "auto". Auto picks the
        narrowest tier that *can* cover the window. If the picked
        tier is empty (fresh daemon - rollup hasn't moved any rows
        yet), falls back finer-and-finer until something hits, so
        a `since=0` call right after install still returns the
        hot-tier samples instead of an empty result.
        """
        if tier == "auto":
            for candidate in self._auto_tier_chain(since):
                rows = self._query_tier(metric, since, candidate)
                if rows:
                    return rows
            return []
        return self._query_tier(metric, since, tier)

    def _auto_tier_chain(self, since: int) -> list[str]:
        """Tiers to try in order of preference. Picks the
        narrowest tier that fits the window first, then falls
        finer-finer for empty-tier robustness."""
        now = int(time.time())
        window = now - since
        if window <= HOT_KEEP_S:
            return ["hot"]
        if window <= WARM_KEEP_S:
            return ["warm", "hot"]
        return ["cool", "warm", "hot"]

    def _query_tier(self, metric: str, since: int, tier: str) -> list[dict]:
        if tier == "hot":
            cur = self.conn.execute(
                "SELECT ts, value FROM samples_hot "
                "WHERE metric = ? AND ts >= ? ORDER BY ts",
                (metric, since))
            return [{"ts": r["ts"], "value": r["value"]} for r in cur]
        table = f"samples_{tier}"
        cur = self.conn.execute(
            f"SELECT ts, min_v, avg_v, max_v FROM {table} "
            f"WHERE metric = ? AND ts >= ? ORDER BY ts",
            (metric, since))
        return [{"ts": r["ts"],
                 "min": r["min_v"],
                 "avg": r["avg_v"],
                 "max": r["max_v"]} for r in cur]

    def latest_per_metric(self) -> dict[str, tuple[int, float]]:
        """Return the most recent (ts, value) for every metric the
        daemon has hot data for. One query, indexed by the
        (metric, ts) primary key - the engine resolves it as a
        per-group MAX in one scan. Powers `get_snapshot` so the
        app can populate every chart's "current" reading from
        a single round-trip instead of N per-metric calls.
        """
        cur = self.conn.execute(
            "SELECT metric, ts, value FROM samples_hot "
            "WHERE (metric, ts) IN "
            "  (SELECT metric, MAX(ts) FROM samples_hot GROUP BY metric)"
        )
        return {r["metric"]: (int(r["ts"]), float(r["value"])) for r in cur}

    def list_metrics(self) -> list[str]:
        """Distinct metric names that have any data right now.
        Source of truth for the RPC list_metrics. Hot tier alone
        is enough - anything dormant for >1 h has fallen out of
        the live data anyway."""
        cur = self.conn.execute(
            "SELECT DISTINCT metric FROM samples_hot ORDER BY metric")
        return [r["metric"] for r in cur]

    def data_version(self) -> int:
        """Changes when another connection has written something."""
        return self.conn.execute("PRAGMA data_version").fetchone()[0]

    def save_copy(self, path: str) -> None:
        """Write a compact, consistent copy of the database to `path`.
        Copying the file instead would miss what is still in the WAL
        and could catch a write of another process halfway."""
        tmp = path + ".tmp"
        for stale in (tmp, path + "-wal", path + "-shm"):
            if os.path.exists(stale):
                os.remove(stale)
        # For root only: the addresses of the user's phones are in it.
        os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        self.conn.execute("VACUUM INTO ?", (tmp,))
        # SQLite does not sync the copy. Renaming an unsynced file over
        # the last good one could leave neither after a power cut.
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)

    def shift_clock(self, since: int, started: int, step: int,
                    now: int) -> None:
        """The clock was wrong until now and has just been set. Move
        what was written with it, from `since` on, to the real time.
        `started` is when this daemon did, by the old clock."""
        self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:         # all of it or nothing
            # In two steps: a row moved straight to its new place could
            # replace one that has not moved yet.
            self.conn.execute(
                "UPDATE samples_hot SET ts = -(ts + ?) WHERE ts >= ?",
                (step, since))
            self.conn.execute(
                "UPDATE OR REPLACE samples_hot SET ts = -ts WHERE ts < 0")
            self.conn.execute(
                "UPDATE events SET ts = ts + ? WHERE ts >= ?", (step, since))
            self.conn.execute(
                "UPDATE push_tokens SET registered = registered + ? "
                "WHERE registered >= ?",
                # A clock that was behind had stood still while the router
                # was off, when no phone could register.
                (step, 0 if step > 0 else started))
            # The next roll makes these buckets again.
            for table in ("samples_warm", "samples_cool"):
                self.conn.execute(
                    f"DELETE FROM {table} WHERE ts >= ? OR ts > ?",
                    (since - COOL_RES_S, now))
            self.conn.execute("DELETE FROM samples_hot WHERE ts > ?", (now,))
        self._promoted.clear()

    # ---- event journal ----

    def add_event(self, event: str, title: str, body: str,
                  ts: Optional[int] = None) -> None:
        self.conn.execute(
            "INSERT INTO events(ts, event, title, body) "
            "VALUES (?, ?, ?, ?)",
            (int(time.time()) if ts is None else ts, event, title, body))
        self.conn.execute(
            "DELETE FROM events WHERE id NOT IN "
            "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
            (EVENTS_KEEP,))
        if event == "client.new":
            self.conn.execute(
                "DELETE FROM events WHERE event = ? AND id NOT IN "
                "(SELECT id FROM events WHERE event = ? "
                " ORDER BY id DESC LIMIT ?)",
                (event, event, CLIENT_EVENTS_KEEP))

    def recent_events(self, limit: int = 200) -> list[dict]:
        """Newest first."""
        cur = self.conn.execute(
            "SELECT id, ts, event, title, body FROM events "
            "ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur]

    # ---- known devices ----

    def unknown_clients(self, macs: list[str]) -> list[str]:
        """Those of `macs` that were never seen before, in order."""
        known = {r["mac"] for r in self.conn.execute(
            "SELECT mac FROM known_clients")}
        return [m for m in macs if m not in known]

    def remember_clients(self, macs: list[str], ts: int) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO known_clients(mac, first_seen) "
            "VALUES (?, ?)", [(m, ts) for m in macs])
        self.conn.execute(
            "DELETE FROM known_clients WHERE mac NOT IN "
            "(SELECT mac FROM known_clients "
            " ORDER BY first_seen DESC LIMIT ?)", (CLIENTS_KEEP,))

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            (key, value))

    def get_meta(self, key: str) -> Optional[str]:
        cur = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else None
