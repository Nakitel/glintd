"""Storage, RPC, pings, the relay connection and the widget push.

    python3 -m unittest discover -s glintd/tests -t .
"""
import http.server
import os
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
from glintd.collectors import internet, pings, throughput
from glintd.rpc import server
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


class Start(Temp):
    def start(self):
        self.patch(daemon, "DEFAULT_DB", os.path.join(self.dir, "live.db"))
        self.patch(daemon, "SNAPSHOT_PATH", os.path.join(self.dir, "flash.db"))
        self.patch(daemon, "detect", lambda: types.SimpleNamespace(
            to_json=lambda: "{}", model="x", firmware_version="x"))
        self.patch(daemon.Daemon, "_active_collectors", lambda self: [])
        d = daemon.Daemon()
        self.addCleanup(lambda: d.store.conn.close())
        return d

    def phones(self, d):
        return d.store.conn.execute(
            "SELECT COUNT(*) FROM push_tokens").fetchone()[0]

    def test_phones_survive_a_restart_but_not_a_reboot(self):
        d = self.start()
        d.store.conn.execute("INSERT INTO push_tokens(token, platform, "
                             "bundle_id, registered) VALUES('t','ios','b',1)")
        d.store.write_hot({"m": 1})
        d._flush_snapshot()
        d.store.write_hot({"later": 1})
        d.store.conn.close()
        again = self.start()
        self.assertEqual(self.phones(again), 1)
        self.assertEqual(again.store.list_metrics(), ["later", "m"])
        again.store.conn.close()
        os.remove(os.path.join(self.dir, "live.db"))
        after_reboot = self.start()
        self.assertEqual(self.phones(after_reboot), 0)
        self.assertEqual(after_reboot.store.list_metrics(), ["m"])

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

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                test.connections.add(self.client_address)
                test.agents.add(self.headers["User-Agent"])
                self.rfile.read(int(self.headers["Content-Length"]))
                body = b'{"ok": true}'
                self.send_response(200)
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
                ("_ssl_context", lambda: None)):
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
        self.patch(snapshot_pusher.time, "time", lambda: clock[0])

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
