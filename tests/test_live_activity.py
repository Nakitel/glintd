"""What the Live Activity and the widgets are told.

    python3 -m unittest discover -s glintd/tests -t .
"""
import json
import os
import tempfile
import time
import types
import unittest
from unittest import mock

from glintd.apns import liveactivity
from glintd.collectors import battery, pings, signal, uplink
from glintd.storage import store as store_mod
from glintd.storage.store import Store

SCHEMA = os.path.join(os.path.dirname(store_mod.__file__), "schema.sql")
CAPS = types.SimpleNamespace(
    model="GL.iNet E5800, Qualcomm Technologies, Inc.", has_modem=True,
    ethernet_ports=[types.SimpleNamespace(name="eth0")])

# Firmware 4.10: no `cell_info` in the list, asked per slot instead.
NETWORKS_410 = {"networks": [
    {"bus": "cpu", "slot": 1, "ipv4": {"ip": "10.0.0.2"}, "carrier": "lifecell"},
    {"bus": "cpu", "slot": 2, "carrier": "Vodafone UA"}]}
CELLS_410 = {
    1: {"signal": [{"band": 3, "earfcn": 1275, "rsrp": -103, "rsrq": -14,
                    "rssi": -69, "sinr": -32768}]},
    2: {"signal": [{"band": 1, "earfcn": 250, "rsrp": -90}]}}
RULES = """\
route_policy.global.enabled='{on}'
route_policy.@rule[0]=rule
route_policy.@rule[0].name='Office'
route_policy.@rule[0].enabled='1'
route_policy.@rule[0].to='dst_net4964'
route_policy.@rule[0].via='wgclient2'
route_policy.@rule[1]=rule
route_policy.@rule[1].name='Travel VPN'
route_policy.@rule[1].enabled='{internet}'
route_policy.@rule[1].from_type='interface'
route_policy.@rule[1].via='wgclient1'
"""


def ubus_410(obj, method, args, timeout):
    if method == "status":
        return {"current_sim_slot": 2}
    return NETWORKS_410 if method == "info" else CELLS_410[args["slot"]]


class ContentState(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(os.path.join(d.name, "t.db"), SCHEMA)
        self.addCleanup(self.store.conn.close)
        self.la = liveactivity.LiveActivityUpdater()
        self.dev, self.ubus = "rmnet_data0", ubus_410
        self.internet, self.on, self.more_rules = "0", "1", ""
        self.up = ["wgclient2", "wgclient1"]
        self.table = "default dev wgclient1 table 1001 proto static"
        self.replies = {None: ("198.51.100.7", "Kyiv", "UA"),
                        "wgclient1": ("203.0.113.9", "Amsterdam", "NL")}
        self.asked = []
        for target, name, fake in (
                (signal, "_info", None),
                (uplink, "default_route_dev", lambda: self.dev),
                (signal, "_ubus", lambda *a: self.ubus(*a)),
                (self.la, "_run", self.run_command)):
            p = mock.patch.object(target, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def run_command(self, cmd, timeout):
        if cmd[0] == "wg":
            now = int(time.time())
            return 0, "".join(
                f"{i}\tkey\tpsk\t{i}.example:51820\t0.0.0.0/0\t{now - 20}\t1\t2\t25\n"
                for i in self.up)
        if cmd[0] == "uci":
            return 0, RULES.format(
                on=self.on, internet=self.internet) + self.more_rules
        if cmd[0] == "ip":
            return 0, "blackhole default table 1002\n" + self.table
        tunnel = cmd[cmd.index("--interface") + 1] if "--interface" in cmd else None
        self.asked.append(tunnel)
        r = self.replies.get(tunnel)
        return (0, json.dumps({"ip": r[0], "city": r[1], "country": r[2],
                               "org": "AS1 Carrier"})) if r else (28, "")

    def state(self):
        return self.la._content_state(self.store, CAPS)

    def put(self, metric, value, ago=10):
        self.store.write_hot({metric: value}, ts=int(time.time()) - ago)

    def test_tunnels_up_do_not_mean_that_the_internet_uses_one(self):
        s = self.state()
        self.assertEqual((s["throughVPN"], s["tunnelsUp"], s["country"]),
                         (False, 2, "UA"))
        self.assertEqual(s["activeTunnels"], ["Office", "Travel VPN"])

    def test_exit_through_a_tunnel(self):
        self.internet = "1"
        s = self.state()
        self.assertEqual((s["throughVPN"], s["activeTunnel"], s["country"],
                          s["publicIP"]),
                         (True, "Travel VPN", "NL", "203.0.113.9"))
        self.assertEqual(self.asked, ["wgclient1"])

    def test_rule_without_a_route_or_with_the_master_switch_off(self):
        self.internet = "1"
        self.table = ""
        self.assertFalse(self.state()["throughVPN"])
        self.table, self.on = "default dev wgclient1 table 1001", "0"
        self.assertFalse(self.state()["throughVPN"])

    def test_kill_switch_of_the_tunnel_asked_about(self):
        self.assertFalse(self.la.kill_switch("wgclient1"))
        self.more_rules = "\nroute_policy.@rule[1].killswitch='1'\n"
        self.assertFalse(self.la.kill_switch("wgclient1"), "the rule is off")
        self.internet = "1"
        self.assertTrue(self.la.kill_switch("wgclient1"))
        self.assertFalse(self.la.kill_switch("wgclient2"))

    def test_older_firmware_puts_the_tunnel_in_the_main_route(self):
        self.dev = "wgclient1"
        self.assertTrue(self.state()["throughVPN"])

    def test_address_is_cached_and_survives_one_failure(self):
        self.state(), self.state()
        self.assertEqual(len(self.asked), 1)
        self.replies = {}
        (key, (at, answer)), = self.la._public_ip.items()
        self.la._public_ip = {key: (at - 301, answer)}
        self.assertEqual(self.state()["country"], "UA")
        self.assertEqual(len(self.asked), 2)
        self.state()
        self.assertEqual(len(self.asked), 2, "waits a minute after a failure")

    def test_signal_of_the_connected_sim_on_firmware_4_10(self):
        s = self.state()
        self.assertEqual((s["signalRSRPdBm"], s["band"], s["carrier"], s["link"]),
                         (-103, "B3", "lifecell", "LTE"))

    def test_no_mobile_details_over_wifi(self):
        self.dev = "wlan-sta0"
        s = self.state()
        self.assertEqual((s["signalRSRPdBm"], s["band"], s["carrier"], s["link"]),
                         (None, None, None, "Wi-Fi"))
        self.assertEqual((s["wanKind"], s["uplinkKind"]), ("wifi", "wifi-repeater"))

    def test_sim_for_the_widgets_and_the_button(self):
        s = self.state()
        self.assertEqual((s["activeSim"], s["wanKind"], s["uplinkKind"]),
                         (1, "cellular", "sim1"))
        # Without a connection it is the one the modem is set to.
        offline = {"networks": [{"bus": "cpu", "slot": 1},
                                {"bus": "cpu", "slot": 2}]}
        self.dev = "eth0"
        self.ubus = lambda o, m, a, t: offline if m == "info" else ubus_410(o, m, a, t)
        signal._info = None
        s = self.state()
        self.assertEqual((s["activeSim"], s["uplinkKind"]), (2, "ethernet"))

    def test_buttons_get_interfaces_and_a_change_of_route_shows(self):
        before = self.la.route_key(self.store)
        self.assertEqual(before, self.la.route_key(self.store))
        self.internet = "1"
        s = self.state()
        self.assertEqual((s["exitTunnel"], s["upTunnels"]),
                         ("wgclient1", ["wgclient2", "wgclient1"]))
        self.assertNotEqual(before, self.la.route_key(self.store))

    def test_speed_of_the_interface_the_internet_uses(self):
        for dev, step in (("rmnet_data0", 1_250_000), ("eth0", 99_000_000)):
            self.put(f"throughput.{dev}.rx_bytes", 0, ago=25)
            self.put(f"throughput.{dev}.rx_bytes", step, ago=15)
        self.assertEqual(self.state()["rxMbps"], 1.0)

    def test_status_and_ping(self):
        self.assertEqual(self.state()["status"], "degraded")
        for host, ms in (("a", 90), ("b", 20), ("c", 30)):
            self.put(f"pings.{host}.rtt_ms", ms)
        s = self.state()
        self.assertEqual((s["status"], s["firstPingMs"]), ("healthy", 30))

    def test_ping_of_the_way_the_clients_take(self):
        """Pings of the router itself go past the tunnel."""
        sent = []
        def push(**kw):
            aps = kw["payload"]["aps"]
            self.assertEqual(aps["stale-date"] - aps["timestamp"], 300)
            sent.append(aps["content-state"])
            return True, []
        cohorts = {("ios.liveactivity", "com.nakitel.glint", "production"): ["t"]}
        self.put("pings.a.rtt_ms", 40)
        with mock.patch.object(liveactivity, "relay_push", push), \
             mock.patch.object(liveactivity, "token_cohorts", lambda *a: cohorts), \
             mock.patch.object(pings, "through", {"wgclient1": 83}.get):
            for self.internet in "01":
                self.la.next_push = 0
                self.la.tick(self.store, CAPS)
        self.assertEqual([(s["firstPingMs"], s["tunnelPingMs"]) for s in sent],
                         [(40, None), (40, 83)])

    def test_urgent_only_when_something_changed_or_every_fourth_minute(self):
        clock, events = [1000.0], []
        cohorts = {("ios.liveactivity", "com.nakitel.glint", "production"): ["t"]}
        self.put("pings.a.rtt_ms", 40, ago=0)
        with mock.patch.object(liveactivity, "relay_push",
                               lambda **kw: events.append(kw["event"]) or (True, [])), \
             mock.patch.object(liveactivity, "token_cohorts", lambda *a: cohorts), \
             mock.patch.object(liveactivity.time, "monotonic", lambda: clock[0]):
            for second in range(8 * 60):
                if second == 300:
                    self.dev = "eth0"
                self.la.tick(self.store, CAPS)
                clock[0] += 1
        self.assertEqual([e == "la.update" for e in events],
                         [True, False, False, False, True, True, False, False])
        self.assertEqual(set(events), {"la.update", "la.refresh"})

    def test_battery(self):
        self.put("battery.pct", 50)
        self.put("battery.charging", 0)
        self.put("battery.current_a", -0.538)
        self.assertIsNone(self.state()["onBatteryFor"],
                          "the charger was never seen")
        now = int(time.time())
        self.store.conn.execute(
            "INSERT INTO samples_warm(metric, ts, min_v, avg_v, max_v) "
            "VALUES('battery.charging', ?, 0, 0.5, 1)", (now - 4580,))
        s = self.state()
        self.assertEqual((s["onBatteryFor"], s["batteryLeft"]),
                         ("1h 16m", "5h 0m"))
        self.put("battery.charging", 1, ago=1)
        s = self.state()
        self.assertEqual((s["onBatteryFor"], s["batteryLeft"]), (None, None))


class PingThroughATunnel(unittest.TestCase):
    def through(self, replies):
        asked = []
        def popen(cmd, **kw):
            asked.append(cmd)
            return mock.Mock(communicate=lambda timeout: (replies[cmd[-1]], ""))
        with mock.patch.object(pings, "_hosts", lambda: list(replies)), \
             mock.patch.object(pings.subprocess, "Popen", popen):
            return pings.through("wgclient3"), asked

    def test_the_middle_one_of_those_that_answer(self):
        ok = ("3 packets transmitted, 3 packets received, 0% packet loss\n"
              "round-trip min/avg/max = 1.0/{}/99.0 ms\n")
        lost = "3 packets transmitted, 0 packets received, 100% packet loss\n"
        ms, asked = self.through({"a": ok.format(91.4), "b": lost,
                                  "c": ok.format(82.6), "d": ok.format(300)})
        self.assertEqual(ms, 91)
        for cmd in asked:
            self.assertEqual(cmd[cmd.index("-I") + 1], "wgclient3")
        self.assertIsNone(self.through({"a": lost})[0])


class Signal(unittest.TestCase):
    def collect(self, ubus):
        with mock.patch.object(signal, "_ubus", ubus), \
                mock.patch.object(signal, "_info", None):
            return signal.collect(None), signal.cells()

    def test_firmware_4_10(self):
        samples, _ = self.collect(ubus_410)
        self.assertEqual(samples, {
            "signal.sim1.rsrp_dbm": -103, "signal.sim1.rsrq_db": -14,
            "signal.sim1.rssi_dbm": -69, "signal.sim2.rsrp_dbm": -90})

    def test_firmware_4_8(self):
        info = {"networks": [{"slot": "2", "ipv4": {"ip": "10.0.0.2"},
                              "cell_info": {"mode": "NR5G-SA TDD", "band": "78",
                                            "rsrp": "-75"}}]}
        samples, cells = self.collect(lambda *a: info)
        self.assertEqual(samples, {"signal.sim2.rsrp_dbm": -75})
        self.assertEqual((cells[2]["band"], cells[2]["tech"], cells[2]["online"]),
                         ("n78", "5G", True))

    def test_5g_beside_an_lte_anchor(self):
        reply = {"signal": [{"band": 3, "earfcn": 1275, "rsrp": -90},
                            {"band": 78, "earfcn": 630000, "rsrp": -95}]}
        _, cells = self.collect(lambda o, m, a, t: reply if m == "cell_info"
                                else {"networks": [{"bus": "cpu", "slot": 1}]})
        self.assertEqual((cells[1]["band"], cells[1]["tech"]), ("B3", "5G"))

    def test_no_answer(self):
        self.assertEqual(self.collect(lambda *a: {})[0], {})


class BatteryCurrent(unittest.TestCase):
    def test_milliamps_and_microamps(self):
        caps = types.SimpleNamespace(has_mcu=False, has_battery=True,
                                     battery_sysfs_path="/x")
        for raw in (-462, -462_000):
            with mock.patch.object(
                    battery, "_read_int",
                    lambda p, raw=raw: raw if p.endswith("current_now") else None):
                self.assertAlmostEqual(
                    battery.collect(caps)["battery.current_a"], -0.462)
