"""Storage, RPC, pings, the relay connection and the widget push.

    python3 -m unittest discover -s glintd/tests -t .
"""
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from glintd import daemon
from glintd.apns import relay_client, snapshot_pusher
from glintd.capabilities import Capabilities
from glintd.collectors import internet, pings, throughput
from glintd.rpc import context, server
from glintd.storage import store as store_mod
from glintd.storage.store import Store

SCHEMA = os.path.join(os.path.dirname(store_mod.__file__), "schema.sql")


class Temp(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.store = self.open("t.db")

    def open(self, name):
        s = Store(os.path.join(self.dir, name), SCHEMA)
        self.addCleanup(s.conn.close)
        return s

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)


class History(Temp):
    START = 1_800_000_000 // 300 * 300

    def run_for(self, hours, value):
        """One sample every 15 s and a roll every minute."""
        clock = [0]
        self.patch(store_mod.time, "time", lambda: clock[0])
        for ts in range(self.START, self.START + hours * 3600, 15):
            clock[0] = ts
            self.store.write_hot({"m": value(ts - self.START)})
            if ts % 60 == 0:
                self.store.roll()

    def test_old_buckets_keep_what_they_were_made_of(self):
        # A peak in the first minute of a five-minute bucket.
        self.run_for(8, lambda s: 100.0 if s == 600 else 10.0)
        row, = [r for r in self.store.query("m", 0, "cool")
                if r["ts"] == self.START + 600]
        self.assertEqual((row["min"], row["max"]), (10, 100))
        self.assertAlmostEqual(row["avg"], 14.5)

    def test_the_kind_of_uplink_is_one_of_those_there_were(self):
        kind = internet._KIND_CODE
        self.patch(store_mod, "HOT_KEEP_S", 10 ** 9)
        clock = [self.START + 600]
        self.patch(store_mod.time, "time", lambda: clock[0])
        minute = [kind["ethernet"]] * 3 + [kind["cellular_sim1"]]
        for n in range(20):
            self.store.write_hot({"internet.kind": minute[n % 4]},
                                 self.START + n * 15)
        self.store.roll()
        for tier in ("warm", "cool"):
            self.assertEqual({r["avg"] for r in self.store.query(
                "internet.kind", 0, tier)}, {float(kind["ethernet"])}, tier)

    def test_no_bucket_is_missing(self):
        self.run_for(8, float)
        for tier, step in (("warm", 60), ("cool", 300)):
            ts = [r["ts"] for r in self.store.query("m", 0, tier)]
            self.assertEqual(ts, list(range(ts[0], ts[-1] + 1, step)), tier)

    def test_goes_on_after_a_restart_and_a_clock_set_back(self):
        self.run_for(1, float)
        self.store = self.open("t.db")
        clock = self.START + 3600
        self.patch(store_mod.time, "time", lambda: clock)
        self.store._promoted["samples_warm"] = clock + 86400
        self.store.write_hot({"m": 1}, ts=clock - 130)
        self.store.roll()
        self.assertLessEqual(self.store._promoted["samples_warm"], clock)

    def test_copy_has_what_is_still_in_the_wal(self):
        self.store.write_hot({"m": 5}, ts=self.START)
        path = os.path.join(self.dir, "copy.db")
        for _ in range(2):      # the second replaces the first
            self.store.save_copy(path)
        c = sqlite3.connect(path)
        self.addCleanup(c.close)
        self.assertEqual(c.execute("SELECT value FROM samples_hot").fetchall(),
                         [(5.0,)])
        self.assertEqual(sorted(f for f in os.listdir(self.dir)
                                if f.startswith("copy")), ["copy.db"])
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_new_devices_do_not_push_the_rest_out_of_the_journal(self):
        self.store.add_event("wan.lost", "t", "b")
        for i in range(store_mod.EVENTS_KEEP + 5):
            self.store.add_event("client.new", "t", str(i))
        rows = self.store.recent_events(1000)
        self.assertEqual(rows[-1]["event"], "wan.lost")
        self.assertEqual(len(rows), store_mod.CLIENT_EVENTS_KEEP + 1)


class Start(Temp):
    def start(self, detect=lambda: Capabilities(model="x"), collectors=()):
        self.patch(daemon, "DEFAULT_DB", os.path.join(self.dir, "live.db"))
        self.patch(daemon, "OLD_DB", os.path.join(self.dir, "old.db"))
        self.patch(daemon, "SNAPSHOT_PATH", os.path.join(self.dir, "flash.db"))
        self.patch(daemon, "detect", detect)
        self.patch(daemon, "discover", lambda: list(collectors))
        d = daemon.Daemon()
        self.addCleanup(lambda: d.store.conn.close())
        return d

    def phones(self, d):
        return [r["token"] for r in d.store.conn.execute(
            "SELECT token FROM push_tokens ORDER BY token")]

    def reboot(self):
        for name in os.listdir(self.dir):
            if name.startswith("live.db"):
                os.remove(os.path.join(self.dir, name))

    def add_phones(self, d, *rows):
        d.store.conn.executemany(
            "INSERT INTO push_tokens(token, platform, bundle_id, registered, "
            "environment) VALUES(?, ?, 'b', ?, ?)",
            [(t, p, int(store_mod.time.time()), e) for t, p, e in rows])

    def test_history_moves_over_from_the_old_place(self):
        old = store_mod.Store(os.path.join(self.dir, "old.db"), SCHEMA)
        old.write_hot({"m": 5})             # still in the WAL
        old.set_meta("boot_ts", "1")
        shutil.copy(old.path, old.path + ".copy")
        shutil.copy(old.path + "-wal", old.path + ".copy-wal")
        old.conn.close()
        for suffix in ("", "-wal"):
            os.replace(old.path + ".copy" + suffix, old.path + suffix)
        d = self.start()
        self.assertEqual(d.store.latest_per_metric()["m"][1], 5)
        self.assertEqual([f for f in os.listdir(self.dir)
                          if f.startswith("old.db")], [])

    def test_database_of_somebody_else_is_not_taken_over(self):
        real = os.path.join(self.dir, "planted")
        store_mod.Store(real, SCHEMA).conn.close()
        c = sqlite3.connect(real)
        c.execute("INSERT INTO meta(key, value) VALUES('boot_ts', '1')")
        c.execute("INSERT INTO push_tokens(token, platform, bundle_id, "
                  "registered, environment) VALUES('evil','ios','b',1,'production')")
        c.commit()
        c.close()
        os.symlink(real, os.path.join(self.dir, "old.db"))
        d = self.start()
        self.assertEqual(self.phones(d), [])
        self.assertFalse(os.path.lexists(os.path.join(self.dir, "old.db")))

    def test_phones_survive_a_restart_and_a_reboot(self):
        d = self.start()
        self.add_phones(d, ("a", "android", None), ("i", "ios", "production"),
                        ("old", "ios", None))
        d.store.write_hot({"m": 1})
        d._flush_snapshot()
        d.store.write_hot({"later": 1})
        d.store.conn.close()
        again = self.start()
        self.assertEqual(self.phones(again), ["a", "i", "old"])
        self.assertEqual(again.store.list_metrics(), ["later", "m"])
        again.store.conn.close()
        self.reboot()
        after_reboot = self.start()
        self.assertEqual(self.phones(after_reboot), ["a", "i"],
                         "nobody knows where to send the oldest one's")
        self.assertEqual(after_reboot.store.list_metrics(), ["m"])

    def test_a_request_before_the_daemon_does_not_hide_the_snapshot(self):
        d = self.start()
        d.store.write_hot({"m": 1})
        d._flush_snapshot()
        d.store.conn.close()
        self.reboot()
        live = os.path.join(self.dir, "live.db")
        for name, value in (("DEFAULT_DB", live),
                            ("SNAPSHOT_PATH", os.path.join(self.dir, "flash.db")),
                            ("SCHEMA_PATH", SCHEMA)):
            self.patch(context, name, value)
        early = context.open_store()
        self.assertEqual(early.list_metrics(), ["m"])
        self.add_phones(types.SimpleNamespace(store=early),
                        ("new", "ios", "production"))
        early.conn.close()
        d = self.start()
        self.assertEqual(self.phones(d), ["new"], "registered before the daemon")
        self.assertEqual(d.store.list_metrics(), ["m"])

    def test_the_time_switched_off_does_not_count_for_a_phone(self):
        d = self.start()
        self.add_phones(d, ("a", "ios", "production"))
        d._flush_snapshot()
        d.store.conn.close()
        self.reboot()
        flash = os.path.join(self.dir, "flash.db")
        month_ago = store_mod.time.time() - 30 * 86400
        os.utime(flash, (month_ago, month_ago))
        c = sqlite3.connect(flash)
        c.execute("UPDATE push_tokens SET registered = ?", (int(month_ago) - 60,))
        c.commit()
        c.close()
        os.utime(flash, (month_ago, month_ago))
        row = self.start().store.conn.execute(
            "SELECT registered FROM push_tokens").fetchone()
        self.assertAlmostEqual(row["registered"], store_mod.time.time() - 60,
                               delta=5)

    def test_the_installer_is_told_after_the_first_round(self):
        d = self.start()
        ready = os.path.join(self.dir, "ready")
        self.patch(daemon, "READY_PATH", ready)
        self.patch(d, "_tick", mock.Mock(side_effect=[RuntimeError("broken")]))
        self.patch(daemon.signal, "signal", lambda *a: None)
        with self.assertRaises(RuntimeError):
            d.run()
        self.assertFalse(os.path.exists(ready))

    def quiet(self, d):
        """One tick is one second, and nothing leaves the machine."""
        self.beats, self.relay = [], True
        self.patch(daemon, "relay_heartbeat",
                   lambda roster: self.beats.append(roster) or self.relay)
        for part in (d.live_activity, d.snapshot_pusher):
            self.patch(part, "tick", lambda *a: None)
        self.patch(d.thresholds, "evaluate", lambda *a: None)
        self.clock = [daemon.time.time(), daemon.time.monotonic()]
        self.patch(daemon.time, "time", lambda: self.clock[0])
        self.patch(daemon.time, "monotonic", lambda: self.clock[1])

    def tick(self, d, seconds, step=0):
        self.clock[0] += step
        for _ in range(seconds):
            self.clock = [t + 1 for t in self.clock]
            d._tick()

    def test_what_is_not_there_at_the_start_is_found_later(self):
        # An install reloads rpcd in the same second: what rpcd publishes
        # is not on ubus then.
        found = Capabilities(model="x", has_wireguard=True)
        looked = []
        def collector(name, field):
            return types.SimpleNamespace(
                NAME=name, INTERVAL_SEC=15,
                requires=lambda caps: getattr(caps, field),
                collect=lambda caps: {name: 1})
        d = self.start(lambda: looked.append(1) or found,
                       [collector("battery", "has_mcu"),
                        collector("tunnels", "has_wireguard")])
        self.quiet(d)
        self.tick(d, 5)
        self.assertEqual(d.store.list_metrics(), ["tunnels"])
        # Now the other one does not answer: it is kept all the same.
        found = Capabilities(model="x", has_mcu=True)
        self.tick(d, 30)
        self.assertEqual(d.store.list_metrics(), ["battery", "tunnels"])
        caps = json.loads(d.store.get_meta("capabilities"))
        self.assertTrue(caps["has_mcu"] and caps["has_wireguard"])
        self.tick(d, 40)
        rows = d.store.conn.execute(
            "SELECT metric, COUNT(*) AS n FROM samples_hot GROUP BY metric")
        self.assertEqual({r["metric"]: r["n"] for r in rows},
                         {"battery": 4, "tunnels": 5})
        self.tick(d, 3600)
        self.assertEqual(len(looked), 4, "not for ever")

    def test_a_failed_second_look_changes_nothing(self):
        answers = [Capabilities(model="x")]
        d = self.start(lambda: answers.pop())
        self.quiet(d)
        self.tick(d, 700)
        self.assertEqual(d.caps, Capabilities(model="x"))
        self.assertGreater(len(self.beats), 3)

    def test_a_removed_phone_does_not_come_back_after_a_power_cut(self):
        d = self.start()
        self.quiet(d)
        self.add_phones(d, ("a", "ios", "production"), ("b", "ios", "production"))
        self.tick(d, 31)
        d.store.conn.execute("DELETE FROM push_tokens WHERE token = 'a'")
        self.tick(d, 31)
        d.store.conn.close()
        self.reboot()
        self.assertEqual(self.phones(self.start()), ["b"])

    def test_heartbeat_sooner_after_a_failure_and_then_what_waited(self):
        d = self.start()
        self.quiet(d)
        sent = []
        self.patch(d.thresholds, "send_waiting", lambda: sent.append(1))
        self.relay = False
        # At 1, 31 and 91 s: twice as long each time.
        self.tick(d, 92)
        self.assertEqual((len(self.beats), sent), (3, []))
        self.relay = True
        self.tick(d, 121)
        self.assertEqual((len(self.beats), len(sent)), (4, 1))

    def test_an_alert_that_waits_brings_the_next_heartbeat_forward(self):
        d = self.start()
        self.quiet(d)
        self.patch(d.thresholds, "send_waiting", lambda: None)
        self.tick(d, 2)
        d.thresholds._waiting.append({"event": "x"})
        self.tick(d, 60)
        self.assertGreaterEqual(len(self.beats), 2)

    def test_clock_set_after_the_boot(self):
        d = self.start()
        self.quiet(d)
        self.add_phones(d, ("a", "ios", "production"))
        d.store.write_hot({"m": 1})
        d.store.write_hot({"earlier": 1}, int(self.clock[0]) - 60)
        written = int(self.clock[0])
        moved = []
        self.patch(d.thresholds, "clock_moved", lambda *a: moved.append(a[0]))
        self.tick(d, 1, step=30 * 86400)
        rows = {r["metric"]: r["ts"] for r in d.store.conn.execute(
            "SELECT metric, ts FROM samples_hot")}
        self.assertAlmostEqual(rows["m"], written + 30 * 86400, delta=1)
        self.assertEqual(moved, [30 * 86400])
        self.assertAlmostEqual(int(d.store.get_meta("boot_ts")),
                               written + 30 * 86400, delta=2)
        self.tick(d, 3700)
        self.assertEqual(self.phones(d), ["a"], "not older than two weeks")
        self.assertEqual(moved, [30 * 86400])

    def test_damaged_snapshot(self):
        with open(os.path.join(self.dir, "flash.db"), "wb") as f:
            f.write(b"not a database" * 500)
        self.assertEqual(self.start().store.list_metrics(), [])


class Rpc(Temp):
    def test_every_method_resolves(self):
        for name in server.HANDLERS.values():
            module, _, function = name.partition(".")
            self.assertTrue(callable(getattr(
                server.importlib.import_module(f"glintd.rpc.{module}"),
                function)), name)

    def test_several_series_at_once(self):
        from glintd.rpc import history
        now = int(store_mod.time.time())
        for i, v in ((2, 1.23456), (1, 4.0)):
            self.store.write_hot({"pings.a.rtt_ms": v, "pings.b.rtt_ms": v,
                                  "sys.load1": v}, ts=now - i)
        self.patch(history, "open_store", lambda: self.store)
        r = server.dispatch("get_histories", {
            "metrics": ["pings.*", "sys.load1", "unknown"], "tier": "hot"})
        self.assertEqual(sorted(r["series"]),
                         ["pings.a.rtt_ms", "pings.b.rtt_ms", "sys.load1"])
        self.assertEqual(r["series"]["sys.load1"],
                         [[now - 2, 1.23], [now - 1, 4]])
        self.assertIn("error", server.dispatch("get_histories", {}))

    def test_a_call_does_not_load_the_network_code(self):
        out = subprocess.run(
            [sys.executable, "-c", "import sys; sys.argv = ['cli', 'x']\n"
             "from glintd.rpc import cli; cli.main()\n"
             "print([m for m in ('ssl', 'http.client', 'dataclasses')"
             " if m in sys.modules])"], capture_output=True, text=True)
        self.assertEqual(out.stdout.splitlines()[-1:], ["[]"], out.stderr)


class SmallPython(unittest.TestCase):
    def test_starts_without_what_openwrt_leaves_out(self):
        # The modules of OpenWrt's packages that install.sh does not
        # ask for. One import of them and the daemon does not start.
        out = subprocess.run([sys.executable, "-c", """
import sys
for m in ("decimal", "asyncio", "unittest", "xml", "ctypes", "curses",
          "dbm", "multiprocessing", "pydoc", "distutils", "readline"):
    sys.modules[m] = None
import glintd.daemon
from glintd.collectors import discover
from glintd.rpc import server
discover()
for name in server.HANDLERS.values():
    server.importlib.import_module("glintd.rpc." + name.partition(".")[0])
"""], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)


class Pings(unittest.TestCase):
    def test_one_round_for_both_collectors(self):
        started = []

        class Ping:
            def __init__(self, cmd, **kw):
                started.append(cmd[-1])
                got = 2 if cmd[-1] == "1.1.1.1" else 0
                self.out = (f"3 packets transmitted, {got} packets received, "
                            "x% packet loss\n")
                if got:
                    self.out += "round-trip min/avg/max = 10.0/20.5/30.0 ms\n"

            def communicate(self, timeout=None):
                return self.out, None

        with mock.patch.object(pings, "_last", None), \
                mock.patch.object(pings.subprocess, "Popen", Ping), \
                mock.patch.object(internet, "_detect_active_kind",
                                  lambda c: "ethernet"):
            a, b = internet.collect(None), pings.collect(None)
        self.assertEqual(started, ["1.1.1.1", "8.8.8.8"])
        self.assertEqual(b, {"pings.1_1_1_1.rtt_ms": 20.5})
        self.assertEqual(a["internet.latency_ms"], 20.5)
        self.assertAlmostEqual(a["internet.loss_pct"], 400 / 6)
        self.assertEqual(internet.INTERVAL_SEC, pings.INTERVAL_SEC)


class Throughput(unittest.TestCase):
    def test_interfaces_that_never_carried_anything(self):
        zero, some = " ".join(["0"] * 16), " ".join(["7"] * 16)
        lines = ("h\nh\nrmnet_data0: %s\nrmnet_data5: %s\n" % (some, zero))
        caps = types.SimpleNamespace(ethernet_ports=[], wifi_radios=[])
        with mock.patch("builtins.open", mock.mock_open(read_data=lines)):
            self.assertEqual(throughput.collect(caps), {
                "throughput.rmnet_data0.rx_bytes": 7,
                "throughput.rmnet_data0.tx_bytes": 7})


class Relay(unittest.TestCase):
    """Against a real server, over plain HTTP."""

    def setUp(self):
        test = self
        self.connections, self.agents = set(), set()
        self.hang_up = False
        self.enrolled, self.paths, self.refuse = True, [], None
        self.reason, self.signatures = b"no", []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                test.connections.add(self.client_address)
                test.agents.add(self.headers["User-Agent"])
                sent = self.rfile.read(int(self.headers["Content-Length"]))
                test.paths.append(self.path.rsplit("/", 1)[1])
                body, status = b'{"ok": true}', 200
                if test.paths[-1] == "enroll":
                    test.enrolled = json.loads(sent) == {
                        "router_id": "r", "router_secret": "s"}
                elif not test.enrolled:
                    body, status = b"router not enrolled\n", 401
                elif test.refuse:
                    body, status = test.reason, test.refuse
                test.signatures.append((self.headers["X-Nonce"],
                                        self.headers["X-Timestamp"]))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                # Closes the idle connection without telling.
                self.close_connection = test.hang_up

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_port
        for name, value in (
                ("_read_secret", lambda: "s"), ("router_id", lambda: "r"),
                ("_unknown_since", None), ("_enrolled_at", None)):
            p = mock.patch.object(relay_client, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(
            relay_client.http.client, "HTTPSConnection",
            lambda host, timeout, context:
            relay_client.http.client.HTTPConnection("127.0.0.1", self.port,
                                                    timeout=timeout))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(relay_client._disconnect)

    def test_one_connection_for_all(self):
        for _ in range(3):
            self.assertTrue(relay_client.heartbeat([]))
        self.assertEqual(relay_client.push(["t"], "ios", "b", "e", {}),
                         (True, []))
        self.assertEqual(len(self.connections), 1)
        self.assertIn(relay_client.VERSION, self.agents.pop())

    def test_the_relay_closed_the_idle_connection(self):
        self.hang_up = True
        for _ in range(3):
            self.assertTrue(relay_client.heartbeat([]))
        self.assertEqual(len(self.connections), 3)

    def test_another_uplink(self):
        self.assertTrue(relay_client.heartbeat([]))
        with mock.patch.object(relay_client, "_still_routed", lambda c: False):
            self.assertTrue(relay_client.heartbeat([]))
        self.assertEqual(len(self.connections), 2)

    def test_no_relay(self):
        self.port = 1
        self.assertFalse(relay_client.heartbeat([]))
        self.assertIsNone(relay_client._conn)

    def push(self):
        return relay_client.push(["t"], "ios", "b", "e", {})[0]

    def test_what_may_be_sent_again(self):
        self.assertIs(self.push(), True)
        for status, again in ((429, None), (503, None), (400, False),
                              (401, False)):
            self.refuse = status
            self.assertIs(self.push(), again, status)
        self.refuse = None
        with mock.patch.object(relay_client.http.client.HTTPConnection,
                               "getresponse", side_effect=TimeoutError):
            self.assertIsNone(self.push(), "it may have arrived")
        self.refuse, self.reason = 401, b"stale timestamp"
        self.assertIsNone(self.push(), "the clock is not set yet")
        self.reason = b"replay"
        self.assertIs(self.push(), True, "the first copy did arrive")
        relay_client._disconnect()
        self.port = 1
        self.assertIs(self.push(), None)

    def test_a_second_try_is_the_same_request(self):
        """So the relay can tell it from a new alert."""
        ticket = {}
        def push():
            return relay_client.push(["t"], "ios", "b", "e", {}, ticket=ticket)[0]
        with mock.patch.object(relay_client.http.client.HTTPConnection,
                               "getresponse", side_effect=TimeoutError):
            self.assertIsNone(push())
        port, self.port = self.port, 1
        self.assertIsNone(push())
        self.port = port
        nonce = ticket["X-Nonce"]
        self.assertIs(push(), True)
        self.assertEqual(self.signatures[-1][0], nonce)
        self.assertEqual(ticket, {})
        # The relay does not take one that is older than 5 min.
        with mock.patch.object(relay_client.http.client.HTTPConnection,
                               "getresponse", side_effect=TimeoutError):
            self.assertIsNone(push())
        nonce = ticket["X-Nonce"]
        ticket["X-Timestamp"] = str(int(ticket["X-Timestamp"]) - 241)
        self.assertIs(push(), True)
        self.assertNotEqual(self.signatures[-1][0], nonce)

    def test_enrolls_itself_when_there_is_a_phone(self):
        self.enrolled = False
        for _ in range(3):
            self.assertTrue(relay_client.heartbeat([]))
        self.assertEqual(self.paths, ["heartbeat"], "nobody to alert")
        self.assertTrue(relay_client.heartbeat([{"token": "t"}]))
        self.assertEqual(self.paths[1:], ["heartbeat", "enroll", "heartbeat"])
        self.assertTrue(relay_client.heartbeat([]))
        self.enrolled = False               # and once an hour at most
        self.assertFalse(relay_client.heartbeat([{"token": "t"}]))
        self.assertIs(self.push(), False)
        self.assertEqual(self.paths.count("enroll"), 1)


class WidgetPush(Temp):
    def test_goes_out_soon_after_the_traffic_takes_another_way(self):
        route, sent, clock = [("sim1",)], [], [1_800_000_000]
        la = types.SimpleNamespace(
            route_key=lambda store: route[0],
            _content_state=lambda store, caps: {"route": route[0]})
        p = snapshot_pusher.SnapshotPusher(la)
        self.store.write_hot({"battery.charging": 0})
        self.patch(snapshot_pusher, "token_cohorts",
                   lambda *a: {("ios", "b", "production"): ["t"]})
        self.patch(snapshot_pusher, "relay_push",
                   lambda **kw: sent.append(clock[0]) or (True, []))
        self.patch(snapshot_pusher.time, "monotonic", lambda: clock[0])

        def run(seconds):
            for _ in range(seconds):
                clock[0] += 1
                p.tick(self.store, None)

        run(300)
        self.assertEqual(len(sent), 1, "the first one, then nothing new")
        route[0] = ("sim2",)
        run(31)
        self.assertEqual(len(sent), 2)
        route[0] = ("sim1",)
        run(60)
        self.assertEqual(len(sent), 2, "too soon after the last one")
        run(90)
        self.assertEqual(len(sent), 3, "but not forgotten")


class Stream(Temp):
    def test_only_the_streams_of_the_same_client_are_replaced(self):
        from glintd.rpc import cli
        def cmd(args):
            return ["python3", "-m", "glintd.rpc.cli", "stream_snapshots", args]
        self.assertEqual(cli._stream_client(cmd('{"client":"ab"}')), "ab")
        self.assertEqual(cli._stream_client(cmd("{}")), "")
        self.assertEqual(cli._stream_client(cmd("x")), "")
        self.assertIsNone(cli._stream_client(["python3", "-m", "glintd.rpc.cli",
                                              "ping", "{}"]))
        self.assertIsNone(cli._stream_client(["grep", "stream_snapshots"]))

    def test_ends_by_itself(self):
        from glintd.rpc import cli
        clock, out = [0.0], []
        self.store.write_hot({"m": 1})
        self.patch(cli, "open_store", lambda: self.store)
        self.patch(cli.time, "monotonic", lambda: clock[0])
        self.patch(cli.time, "sleep",
                   lambda s: clock.__setitem__(0, clock[0] + s))
        self.patch(cli.sys, "stdout", types.SimpleNamespace(
            write=out.append, flush=lambda: None))
        cli._run_stream({"client": "a"})
        self.assertEqual(clock[0], cli.STREAM_LIFETIME_S)
        self.assertIn('"samples"', out[0])

    def test_goes_on_for_an_app_that_does_not_open_the_next_one(self):
        from glintd.rpc import cli
        clock = [0.0]
        class Enough(Exception):
            pass
        def sleep(s):
            clock[0] += s
            if clock[0] > cli.STREAM_LIFETIME_S * 3:
                raise Enough
        self.patch(cli, "open_store", lambda: self.store)
        self.patch(cli.time, "monotonic", lambda: clock[0])
        self.patch(cli.time, "sleep", sleep)
        self.patch(cli.sys, "stdout", types.SimpleNamespace(
            write=lambda s: None, flush=lambda: None))
        with self.assertRaises(Enough):
            cli._run_stream({})
