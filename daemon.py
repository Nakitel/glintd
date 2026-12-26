#!/usr/bin/env python3
"""glintd entrypoint. procd-supervised long-running process.

Lifecycle:
    1. Detect capabilities at startup, and look a few more times for
       what was missing (DETECT_AGAIN).
    2. Build the active collector set: each module's `requires(caps)`
       is consulted, modules that say "no" are left out.
    3. Schedule each collector at its declared INTERVAL_SEC.
    4. Run the rollup task every 60 s.

Requests of the app do not come here: each is a process of its own that
reads the same database, see rpc/server.py.

We deliberately don't fork. procd already restarts us on crash;
self-supervision would just hide bugs.
"""
from __future__ import annotations
import os
import signal
import sqlite3
import stat
import sys
import time
from dataclasses import fields, replace
from pathlib import Path

# Make `from glintd.x` imports work whether we're running from
# /etc/glintd/ (production) or from the source tree.
HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from glintd.capabilities import detect, Capabilities
from glintd.collectors import discover
from glintd.storage.store import DB_PATH, SNAPSHOT_PATH, Store, restore
from glintd.apns.recipients import phones
from glintd.apns.thresholds import ThresholdEngine
from glintd.apns.liveactivity import LiveActivityUpdater
from glintd.apns.snapshot_pusher import SnapshotPusher
from glintd.apns.relay_client import heartbeat as relay_heartbeat

DEFAULT_DB    = DB_PATH
# Where 1.1.5 and older had it.
OLD_DB        = "/tmp/glintd.db"
READY_PATH    = os.path.join(os.path.dirname(DB_PATH), "ready")
SCHEMA_PATH   = str(HERE / "storage" / "schema.sql")
ROLL_INTERVAL = 60
SNAPSHOT_INTERVAL = 30 * 60   # 30 min - survives reboots
# Prune push tokens that haven't been re-registered in this long.
# The apps re-register on every launch, so a token absent from a
# register call for two weeks means the user moved their device off this
# router profile, uninstalled the app, or the token was rotated. Either
# way pushing to it is wasted.
TOKEN_TTL_S       = 14 * 86400
TOKEN_PRUNE_EVERY = 3600       # check once an hour - cheap query
# Heartbeat to the relay's watchdog. 120 s cadence pairs with the
# relay-side 360 s offline threshold (3 missed beats + grace).
# Sent even with no registered push tokens: the relay keeps the last
# list it saw, so going quiet after the last token is removed makes it
# alert that phone about a router that is up. An empty list tells it
# there is nobody left to alert.
HEARTBEAT_EVERY = 120
# After one that failed: alerts wait for the relay, and once the router
# has been offline for longer the relay waits for us. Twice as long each
# time, up to the above: every try holds the collectors up.
HEARTBEAT_RETRY = 30
# Seconds after the start. At boot, and right after an install (which
# reloads rpcd), what other services publish may not be on ubus yet.
DETECT_AGAIN = (30, 120, 600)
# A clock that jumps by more than this was wrong. Most of these routers
# have no battery for it and start with the time of the last shutdown.
CLOCK_STEP_S = 10


class Daemon:
    def __init__(self):
        self.caps: Capabilities = detect()
        self._move_old_db()
        if restore(DEFAULT_DB, SNAPSHOT_PATH, SCHEMA_PATH):
            print(f"[glintd] restored snapshot from {SNAPSHOT_PATH}",
                  flush=True)
        self.store = Store(DEFAULT_DB, SCHEMA_PATH)
        self.store.set_meta("capabilities", self.caps.to_json())
        # Daemon boot timestamp - read by ping.py to compute
        # uptime (the CLI is a fresh process per call, so it
        # can't measure its own runtime).
        self._started = time.monotonic()
        self._clock = time.time() - self._started
        self.store.set_meta("boot_ts", str(int(time.time())))
        self.collectors = self._active_collectors()
        self.next_due: dict[str, float] = {
            m.NAME: 0.0 for m in self.collectors
        }
        self._detect_at = [self._started + s for s in DETECT_AGAIN]
        # {collector: whether its last round had any samples}
        self.had_samples: dict[str, bool] = {}
        self.next_roll = 0.0
        self.next_snapshot = time.monotonic() + SNAPSHOT_INTERVAL
        # Not at once: while the router was off for some weeks no phone
        # could register, and the clock may still be wrong.
        self.next_token_prune = time.monotonic() + TOKEN_PRUNE_EVERY
        # First heartbeat fires immediately so a daemon restart
        # clears any stale "offline" state on the relay before the
        # user notices.
        self.next_heartbeat_tick = 0.0
        self._relay_ok: bool | None = None
        self._heartbeat_retry = HEARTBEAT_RETRY
        # The phones as of the last snapshot; see _tick.
        self._saved_phones = self._phones()
        # Threshold engine - runs after each tick so push events
        # see the just-written hot rows. No-op until any push
        # tokens are registered.
        self.thresholds = ThresholdEngine()
        self.next_thresholds = 0.0
        # Live Activity content-state push, self-paced.
        self.live_activity = LiveActivityUpdater()
        # Widget-snapshot push (background channel). Cadence is
        # adaptive: 5 min on charging, 15 min on battery, payload
        # dedup so an idle router stops pushing entirely. Reuses
        # `live_activity._content_state` so both surfaces share
        # field semantics. Self-paced; tick every loop is fine.
        self.snapshot_pusher = SnapshotPusher(self.live_activity)
        self.running = True

    def _active_collectors(self) -> list:
        """Filter `discover()` output by each module's `requires(caps)`.
        Logs the active set once at startup so the install path
        can verify what it ended up wiring up."""
        out = []
        for mod in discover():
            try:
                if mod.requires(self.caps):
                    out.append(mod)
                    print(f"[glintd] enabled: {mod.NAME} "
                          f"@ {mod.INTERVAL_SEC}s",
                          flush=True)
                else:
                    print(f"[glintd] skipped: {mod.NAME} "
                          f"(capability missing)",
                          flush=True)
            except Exception as e:
                # Don't let one bad module crash the daemon.
                print(f"[glintd] error inspecting {mod.NAME}: {e}",
                      flush=True)
        return out

    def _detect_again(self) -> None:
        """Only adds: what was found once stays, also when it does not
        answer at this moment."""
        now = detect()
        caps = replace(self.caps, **{
            f.name: getattr(now, f.name) for f in fields(now)
            if not getattr(self.caps, f.name)})
        if caps == self.caps:
            return
        print("[glintd] found more than at the start", flush=True)
        self.caps = caps
        self.store.set_meta("capabilities", caps.to_json())
        self.collectors = self._active_collectors()
        for mod in self.collectors:
            self.next_due.setdefault(mod.NAME, 0.0)

    def _wal_inode(self) -> int | None:
        """Inode of the current `glintd.db-wal`, or None when
        absent. Used to detect file rotation while we hold an open
        fd."""
        try:
            return os.stat(DEFAULT_DB + "-wal").st_ino
        except OSError:
            return None

    def _check_wal_inode_drift(self) -> None:
        """If the WAL inode changed since we last opened it, our
        writer's fd is pointing at a now-orphaned file. Common on
        tmpfs after checkpoint races. Reopens immediately."""
        cur = self._wal_inode()
        if cur is None:
            return
        prev = getattr(self, "_known_wal_inode", None)
        if prev is None:
            self._known_wal_inode = cur
            return
        if cur != prev:
            self._reopen_store(
                f"WAL inode rotated ({prev} → {cur}); writer's fd is stale")
            self._known_wal_inode = self._wal_inode()

    def _guard_wal(self) -> None:
        """Detect WAL-write isolation and recover.

        We've seen the daemon's writer connection silently lose
        write visibility - collectors log success, write_hot
        returns clean, but RPC reads (and CLI sqlite3) see stale
        data. Two known triggers: tmpfs unlinks glintd.db-wal
        while we hold an open fd, and (more rarely) a sqlite
        auto-checkpoint that leaves the connection in a state where
        subsequent writes don't land in the main DB.

        Heartbeat-based detection: every ~30 s we stamp a
        monotonically-increasing token into `meta` via the writer
        connection, then read it back through a *fresh*
        connection. A drift between the two means new writes
        aren't surfacing. We then reopen.

        File-presence check stays as a cheap first pass - if both
        -wal and -shm vanish, we know we're in zombie state without
        waiting for the heartbeat round-trip."""
        wal = DEFAULT_DB + "-wal"
        shm = DEFAULT_DB + "-shm"
        if not os.path.isfile(wal) and not os.path.isfile(shm):
            self._reopen_store("WAL+SHM files missing")
            return
        # Heartbeat - every 30 s. Cheap on the writer; the verify
        # uses a fresh sqlite handle so stale-snapshot bugs surface.
        now_mono = time.monotonic()
        if now_mono < getattr(self, "_next_heartbeat", 0.0):
            return
        self._next_heartbeat = now_mono + 30
        token = f"{int(time.time())}.{now_mono:.3f}"
        try:
            self.store.set_meta("__heartbeat", token)
        except Exception as e:
            print(f"[glintd] heartbeat write failed: {e}", flush=True)
            return
        # Verify via independent connection so the zombie path
        # can't satisfy the read with the writer's own buffer.
        try:
            verifier = sqlite3.connect(DEFAULT_DB,
                                       isolation_level=None,
                                       check_same_thread=False)
            cur = verifier.execute(
                "SELECT value FROM meta WHERE key = '__heartbeat'")
            row = cur.fetchone()
            verifier.close()
        except Exception as e:
            print(f"[glintd] heartbeat verify failed: {e}", flush=True)
            return
        if row is None or row[0] != token:
            seen = (row[0] if row else "<none>")
            self._reopen_store(
                f"heartbeat drift - wrote {token!r}, read {seen!r}")

    def _reopen_store(self, reason: str) -> None:
        print(f"[glintd] reopening sqlite - {reason}", flush=True)
        try:
            self.store.conn.close()
        except Exception:
            pass
        self.store = Store(DEFAULT_DB, SCHEMA_PATH)
        self.store.set_meta("capabilities", self.caps.to_json())
        self._next_heartbeat = 0.0
        self._known_wal_inode = self._wal_inode()

    def _move_old_db(self) -> None:
        """Keep the history over the update from a version that had its
        database in /tmp. Only a file that is root's own: anybody can
        put one there."""
        try:
            old = os.lstat(OLD_DB)
        except OSError:
            return
        ours = stat.S_ISREG(old.st_mode) and old.st_uid == os.geteuid()
        if ours:
            os.makedirs(os.path.dirname(DEFAULT_DB), mode=0o700,
                        exist_ok=True)
            self._remove_db(DEFAULT_DB)
        for suffix in ("", "-wal"):
            try:
                if ours and os.lstat(OLD_DB + suffix).st_uid == old.st_uid:
                    os.rename(OLD_DB + suffix, DEFAULT_DB + suffix)
            except OSError:
                pass
        self._remove_db(OLD_DB)

    @staticmethod
    def _remove_db(path: str) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass

    def _flush_snapshot(self):
        """Copy the live DB to flash, for the next boot."""
        try:
            os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
            self._saved_phones = self._phones()
            self.store.save_copy(SNAPSHOT_PATH)
        except (OSError, sqlite3.Error) as e:
            print(f"[glintd] snapshot flush failed: {e}", flush=True)

    def _tick(self) -> None:
        """One scheduler tick. Runs collectors that have come due,
        the rollup at its interval, and the snapshot at its."""
        try:
            self._watch_clock()
        except Exception as e:
            print(f"[glintd] setting the clock failed: {e}", flush=True)
        now_mono = time.monotonic()
        self._check_wal_inode_drift()
        self._guard_wal()
        if self._detect_at and now_mono >= self._detect_at[0]:
            del self._detect_at[0]
            try:
                self._detect_again()
            except Exception as e:
                print(f"[glintd] detecting again failed: {e}", flush=True)
        for mod in self.collectors:
            if now_mono < self.next_due[mod.NAME]:
                continue
            self.next_due[mod.NAME] = now_mono + mod.INTERVAL_SEC
            try:
                samples = mod.collect(self.caps)
                if samples:
                    self.store.write_hot(samples)
                    # Read-back verification: the writer connection
                    # should immediately see one of the rows it just
                    # wrote. If it doesn't, the writer's WAL is
                    # disconnected - reopen and re-apply the batch.
                    sample_metric = next(iter(samples))
                    cur = self.store.conn.execute(
                        "SELECT 1 FROM samples_hot "
                        "WHERE metric = ? ORDER BY ts DESC LIMIT 1",
                        (sample_metric,))
                    if cur.fetchone() is None:
                        print(f"[glintd] write-readback miss on "
                              f"{sample_metric!r} - reopening",
                              flush=True)
                        self._reopen_store("write-readback miss")
                        # Replay the batch on the fresh connection.
                        try:
                            self.store.write_hot(samples)
                        except Exception as e:
                            print(f"[glintd] replay after reopen "
                                  f"failed: {e}", flush=True)
                # Only changes are logged. A line for every round made
                # up two thirds of the router's log, which keeps just
                # the last few hundred lines of all its services.
                if self.had_samples.get(mod.NAME) != bool(samples):
                    self.had_samples[mod.NAME] = bool(samples)
                    print(f"[glintd] {mod.NAME}: "
                          f"{len(samples) or 'no'} samples", flush=True)
            except Exception as e:
                # Single bad probe shouldn't take down the daemon.
                print(f"[glintd] {mod.NAME} collect failed: {e}",
                      flush=True)
        if now_mono >= self.next_roll:
            self.next_roll = now_mono + ROLL_INTERVAL
            try:
                self.store.roll()
            except Exception as e:
                print(f"[glintd] roll failed: {e}", flush=True)
        if now_mono >= self.next_snapshot:
            self.next_snapshot = now_mono + SNAPSHOT_INTERVAL
            self._flush_snapshot()
        # See TOKEN_TTL_S.
        if now_mono >= self.next_token_prune:
            self.next_token_prune = now_mono + TOKEN_PRUNE_EVERY
            try:
                cutoff = int(time.time()) - TOKEN_TTL_S
                cur = self.store.conn.execute(
                    "DELETE FROM push_tokens WHERE registered < ?",
                    (cutoff,))
                if cur.rowcount > 0:
                    print(f"[glintd] pruned {cur.rowcount} stale "
                          f"push_tokens (older than "
                          f"{TOKEN_TTL_S // 86400}d)", flush=True)
            except Exception as e:
                print(f"[glintd] token prune failed: {e}", flush=True)
        # Threshold engine - runs every 30 s (slower than the 15 s
        # collectors so we don't burn requests on micro-fluctuation
        # but fast enough that wan.lost lands within ~30 s of the
        # actual outage). Runs without registered phones too: it
        # also keeps the event journal.
        if now_mono >= self.next_thresholds:
            self.next_thresholds = now_mono + 30
            try:
                self.thresholds.evaluate(
                    self.store, self.caps, phones(self.store))
                # A phone added or removed must be so after a power cut
                # too, not only after the next regular snapshot.
                if self._phones() != self._saved_phones:
                    self._flush_snapshot()
                if self.thresholds.has_waiting:
                    self.next_heartbeat_tick = min(
                        self.next_heartbeat_tick,
                        now_mono + self._heartbeat_retry)
            except Exception as e:
                print(f"[glintd] thresholds failed: {e}", flush=True)
        # Heartbeat to the relay watchdog. Bundles the full token
        # meta so the relay can fan out without contacting us if it
        # later trips - and includes per-token muted CSV so the
        # relay can honour disabled_events from the app side.
        if now_mono >= self.next_heartbeat_tick:
            self.next_heartbeat_tick = now_mono + HEARTBEAT_EVERY
            try:
                if self._send_heartbeat():
                    self._heartbeat_retry = HEARTBEAT_RETRY
                    self.thresholds.send_waiting()
                else:
                    self.next_heartbeat_tick = now_mono + self._heartbeat_retry
                    self._heartbeat_retry = min(self._heartbeat_retry * 2,
                                                HEARTBEAT_EVERY)
            except Exception as e:
                print(f"[glintd] heartbeat failed: {e}", flush=True)
        try:
            self.live_activity.tick(self.store, self.caps)
        except Exception as e:
            print(f"[glintd] live activity tick failed: {e}",
                  flush=True)
        # Widget-snapshot push (silent background, adaptive
        # cadence). Self-rate-limits to 5-15 min based on charge
        # state; idempotent on identical payloads. Tick is cheap
        # (one SQL on charging-state) when not yet due.
        try:
            self.snapshot_pusher.tick(self.store, self.caps)
        except Exception as e:
            print(f"[glintd] snapshot push tick failed: {e}",
                  flush=True)

    def _watch_clock(self) -> None:
        now_mono = time.monotonic()
        clock = time.time() - now_mono
        step = clock - self._clock
        if abs(step) < CLOCK_STEP_S:
            self._clock = clock
            return
        now = int(time.time())
        # The last hour at most, and nothing from before this start: what
        # an earlier run wrote had the right time.
        up = now_mono - self._started
        since = int(now - step - min(3600, up))
        print(f"[glintd] the clock moved by {round(step)} s", flush=True)
        self.store.shift_clock(since, int(now - step - up), round(step), now)
        self.store.set_meta("boot_ts", str(int(now - up)))
        self.thresholds.clock_moved(round(step), now)
        self._clock = clock

    def _phones(self) -> set[tuple]:
        """What the snapshot has to have of the registered phones."""
        return {tuple(r) for r in self.store.conn.execute(
            "SELECT token, environment, disabled_events FROM push_tokens")}

    def _send_heartbeat(self) -> bool:
        ok = relay_heartbeat(self._heartbeat_roster())
        # The relay is allowed to be unreachable (Cloudflare blip, router
        # on a metered link): only changes are logged.
        if ok != self._relay_ok and (self._relay_ok is not None or not ok):
            print(f"[glintd] relay {'reached again' if ok else 'unreachable'}",
                  flush=True)
        self._relay_ok = ok
        return ok

    def _heartbeat_roster(self) -> list[dict]:
        """Roster blob sent with each heartbeat. The relay keeps it per
        router so the watchdog can send an offline alert without us being
        reachable: one entry per phone, with what the relay needs to
        route it and what is muted there."""
        return [{"token":       p["token"],
                 "platform":    p["platform"],
                 "bundle_id":   p["bundle_id"],
                 "environment": p["environment"],
                 "muted":       ",".join(sorted(p["disabled_events"]))}
                for p in phones(self.store)]

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        print(f"[glintd] running (model={self.caps.model!r}, "
              f"firmware={self.caps.firmware_version!r})", flush=True)
        self._tick()
        # The installer waits for this: a version that does not get so far
        # makes room for the one before it.
        try:
            with open(READY_PATH, "w") as f:
                f.write(str(os.getpid()))
        except OSError as e:
            print(f"[glintd] {READY_PATH}: {e}", flush=True)
        while self.running:
            time.sleep(1.0)
            self._tick()
        # Shutdown - final snapshot so a clean stop preserves the
        # whole 24 h ring.
        self._flush_snapshot()
        print("[glintd] stopped", flush=True)

    def _stop(self, *_):
        self.running = False


if __name__ == "__main__":
    Daemon().run()
