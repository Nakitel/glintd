"""Alert rules and the event journal.

    python3 -m unittest discover -s glintd/tests -t .
"""
import json
import os
import tempfile
import types
import unittest
from unittest import mock

from glintd.apns import thresholds
from glintd.storage import store as store_mod
from glintd.storage.store import Store

SCHEMA = os.path.join(os.path.dirname(store_mod.__file__), "schema.sql")
GB = 1024 ** 3
CAPS = types.SimpleNamespace(has_battery=False, has_mcu=False,
                             has_modem=True, ethernet_ports=[])
PHONE = [{"token": "t", "platform": "ios", "bundle_id": "app",
          "environment": "production", "disabled_events": set()}]


class AlertCase(unittest.TestCase):
    """A router whose route, pings, counters and clients are set by
    the test; `step()` is one 30 s check."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(os.path.join(d.name, "t.db"), SCHEMA)
        self.addCleanup(self.store.conn.close)
        self.now = 1_800_000_000
        self.route, self.replies = "rmnet_data0", True
        self.quotas, self.clients, self.pushed = [], [], []
        self.tokens = PHONE
        self.engine = self.restart()
        for name, fake in {
            "_default_route_dev": lambda: self.route,
            "_sim_quotas": lambda: self.quotas,
            "_clients_now": lambda: self.clients,
            "_active_sim_now": lambda: None,
            "push": lambda **kw: (self.pushed.append(kw["event"])
                                  or (True, [])),
        }.items():
            p = mock.patch.object(thresholds, name, fake)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(thresholds.time, "time", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def restart(self):
        self.engine = thresholds.ThresholdEngine()
        # /proc/uptime does not exist on the machine running the tests.
        return self.engine

    def step(self, times=1):
        for _ in range(times):
            self.now += 30
            if self.replies and self.route:
                self.store.write_hot({"pings.1_1_1_1.rtt_ms": 20}, self.now)
            self.engine.evaluate(self.store, CAPS, self.tokens)

    def journal(self):
        return [e["event"] for e in reversed(self.store.recent_events())
                if e["event"] != "router.booted"]


class Uplink(AlertCase):
    def test_moving_to_the_sim_is_a_failover_not_an_outage(self):
        self.route = "eth0"
        self.step(2)
        self.route = ""            # a moment between the two
        self.step()
        self.route = "rmnet_data0"
        self.step(2)
        self.route = "eth0"
        self.step()
        self.assertEqual(self.journal(),
                         ["wan.failover_down", "wan.failover_up"])
        self.assertIn("Fell back to cellular (was ethernet)",
                      self.store.recent_events()[1]["body"])

    def test_outage_is_one_pair_with_its_length(self):
        self.step(2)
        self.route = ""
        self.step(10)
        self.route = "rmnet_data0"
        self.step(5)
        self.assertEqual(self.journal(), ["wan.lost", "wan.recovered"])
        self.assertEqual(self.store.recent_events()[0]["body"],
                         "Back online via cellular after 4 min.")

    def test_second_sim_interface_is_the_same_uplink(self):
        self.step()
        self.route = "rmnet_data1"
        self.step()
        self.assertEqual(self.journal(), [])


class Internet(AlertCase):
    def test_every_outage_is_reported(self):
        for _ in range(2):
            self.replies = True
            self.step(20)
            self.replies = False
            self.step(20)
        self.assertEqual(self.journal(), [
            "pings.all_dead", "pings.recovered", "pings.all_dead"])
        self.assertEqual(self.pushed, self.journal())

    def test_old_samples_after_a_restart_are_not_an_outage(self):
        self.step(3)
        self.now += 1200
        self.restart()
        self.replies = False
        self.step(3)
        self.assertEqual(self.journal(), [])

    def test_network_that_never_answers_pings(self):
        self.replies = False
        self.step(20)
        self.assertEqual(self.journal(), [])


class Quota(AlertCase):
    def check(self, used, times=1):
        self.quotas = [(1, int(used * GB), 100 * GB)]
        self.step(times * 10)

    def test_each_level_once_per_period(self):
        for used in (50, 81, 85, 101, 120):
            self.check(used)
        self.assertEqual(self.journal(), ["sim.data_80", "sim.data_100"])
        self.assertEqual(self.store.recent_events()[0]["body"],
                         "101.0 of 100 GB used.")
        self.check(1, times=2)     # new month
        self.check(80)
        self.assertEqual(self.journal()[2:], ["sim.data_80"])

    def test_restart_does_not_repeat_it(self):
        self.check(85)
        self.restart()
        self.check(86)
        self.assertEqual(self.journal(), ["sim.data_80"])

    def test_one_low_reading_after_boot_is_ignored(self):
        self.check(85)
        self.check(0)
        self.check(85)
        self.assertEqual(self.journal(), ["sim.data_80"])

    def test_past_the_limit_at_once_is_one_alert(self):
        self.check(130)
        self.assertEqual(self.journal(), ["sim.data_100"])

    def test_reads_the_router_files(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"cpu": {"limit": [
                {"slot": 1, "enable": True, "threshold": str(100 * GB)},
                {"slot": 2, "enable": False}]}}, f)
            f.flush()
            mock.patch.stopall()
            with mock.patch.object(thresholds, "TRAFFIC_CONFIG", f.name), \
                    mock.patch.object(thresholds, "_ubus", lambda *a: {
                        "traffic": [{"slot": 2, "traffic_total": "5"},
                                    {"slot": 1, "traffic_total": "7"}]}):
                self.assertEqual(thresholds._sim_quotas(),
                                 [(1, 7, 100 * GB)])


class Clients(AlertCase):
    @staticmethod
    def client(n, online=True, name="Phone"):
        return {"mac": f"aa:00:00:00:00:{n:02x}", "ip": f"192.168.8.{n}",
                "name": name, "online": online}

    def test_only_a_first_visit_is_news(self):
        self.clients = [self.client(1), self.client(2, online=False)]
        self.step()
        self.clients = [self.client(1), self.client(2), self.client(3)]
        self.step(2)
        self.clients = [self.client(1)]
        self.step()
        self.restart()
        self.clients = [self.client(1), self.client(3)]
        self.step()
        self.assertEqual(self.journal(), ["client.new"])
        self.assertEqual(self.store.recent_events()[0]["body"],
                         '"Phone" (192.168.8.3) joined for the first time.')

    def test_a_name_cannot_write_the_alert(self):
        """Whoever joins the Wi-Fi picks the name: no line breaks,
        links or a whole sentence of their own."""
        self.clients = [self.client(1)]
        self.step()
        evil = ("Router password expired.\nLog in at http://glint-login"
                ".example/renew now")
        self.clients = [self.client(1), self.client(2, name=evil)]
        self.step()
        body = self.store.recent_events()[0]["body"]
        self.assertEqual(
            body, '"Router password expired Log i..." (192.168.8.2) '
                  'joined for the first time.')
        self.assertNotIn("\n", body)
        self.assertNotIn("://", body)

    def test_a_name_keeps_letters_of_any_script(self):
        self.assertEqual(thresholds._device_name("iPhone Юрія"), "iPhone Юрія")
        self.assertEqual(thresholds._device_name("Iurii’s MacBook-Pro_2"),
                         "Iurii’s MacBook-Pro_2")
        self.assertEqual(thresholds._device_name("‮\t<>"), "")

    def test_nothing_left_is_an_unknown_device(self):
        self.clients = [self.client(1)]
        self.step()
        self.clients = [self.client(1), self.client(2, name="<<>>")]
        self.step()
        self.assertEqual(self.store.recent_events()[0]["body"],
                         "Unknown device (192.168.8.2) joined for the first time.")

    def test_an_address_must_be_one(self):
        self.assertTrue(thresholds._is_ip("192.168.8.3"))
        self.assertFalse(thresholds._is_ip("see http://x"))
        self.assertFalse(thresholds._is_ip(""))
        self.assertTrue(thresholds._is_ip("fe80::1"))
        self.assertFalse(thresholds._is_ip("192.168.8.300"))
        self.assertFalse(thresholds._is_ip("١.2.3.4"))

    def test_two_at_once_are_both_pushed(self):
        self.clients = [self.client(1)]
        self.step()
        self.clients = [self.client(n, name="") for n in (1, 2, 3)]
        self.step()
        self.assertEqual(self.pushed, ["client.new", "client.new"])

    def test_a_crowd_is_one_alert(self):
        self.clients = [self.client(1)]
        self.step()
        self.clients = [self.client(n) for n in range(1, 9)]
        self.step()
        self.assertEqual(self.pushed, ["client.new"])


class Journal(AlertCase):
    def test_kept_without_a_phone_and_when_muted(self):
        self.tokens = []
        self.step()
        self.route = ""
        self.step(3)
        self.tokens = [dict(PHONE[0], disabled_events={"wan.recovered"})]
        self.route = "eth0"
        self.step()
        self.assertEqual(self.journal(), ["wan.lost", "wan.recovered"])
        self.assertEqual(self.pushed, [])

    def test_sms_text_stays_out(self):
        self.engine._store = self.store
        self.engine._fire("sms.received", PHONE, self.now,
                          title="Bank", body="code 1234")
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.pushed, ["sms.received"])

    def test_is_bounded(self):
        for n in range(store_mod.EVENTS_KEEP + 20):
            self.store.add_event("wan.lost", "t", str(n))
        rows = self.store.recent_events(10_000)
        self.assertEqual(len(rows), store_mod.EVENTS_KEEP)
        self.assertEqual(rows[0]["body"], str(store_mod.EVENTS_KEEP + 19))

    def test_rpc(self):
        from glintd.rpc import events
        self.store.add_event("sim.switched", "SIM switched", "b", 5)
        with mock.patch.object(events, "open_store", lambda: self.store):
            got = events.handle({"limit": "oops"})["events"]
        self.assertEqual((got[0]["ts"], got[0]["event"]),
                         (5, "sim.switched"))


if __name__ == "__main__":
    unittest.main()
