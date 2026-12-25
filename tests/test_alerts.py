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
from glintd.collectors import signal, tunnels, uplink
from glintd.storage import store as store_mod
from glintd.storage.store import Store

SCHEMA = os.path.join(os.path.dirname(store_mod.__file__), "schema.sql")
GB = 1024 ** 3
CAPS = types.SimpleNamespace(has_battery=True, has_mcu=False,
                             has_modem=True, has_wireguard=True,
                             model="GL.iNet E5800", ethernet_ports=[])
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
        self.battery, self.sim, self.peers = None, None, []
        self.uptime = 86400
        # What the relay client answers: None when it is out of reach.
        self.relay = True
        self.tokens = PHONE
        self.engine = self.restart()
        for target, name, fake in (
            (uplink, "default_route_dev", lambda: self.route),
            (signal, "online_slot", lambda: self.sim),
            (tunnels, "peers", lambda: self.peers),
            (thresholds, "_tunnel_name", lambda i: f"[{i}]"),
            (thresholds, "_sim_quotas", lambda: self.quotas),
            (thresholds, "_clients_now", lambda: self.clients),
            (thresholds, "router_id", lambda: "r1"),
            (thresholds, "push", self.push),
            (thresholds.recipients, "phones", lambda store: self.tokens),
            (thresholds.time, "time", lambda: self.now),
            (thresholds.time, "monotonic", lambda: self.now),
            (thresholds, "_router_uptime", lambda: self.uptime),
        ):
            p = mock.patch.object(target, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def push(self, **kw):
        if self.relay:
            self.pushed.append(kw["event"])
            self.last = kw["payload"]
            self.reached = kw["tokens"]
        return self.relay, []

    def restart(self):
        self.engine = thresholds.ThresholdEngine()
        return self.engine

    def step(self, times=1):
        for _ in range(times):
            self.now += 30
            if self.replies and self.route:
                self.store.write_hot({"pings.1_1_1_1.rtt_ms": 20}, self.now)
            if self.battery:
                self.store.write_hot({
                    "battery.pct": self.battery[0],
                    "battery.charging": self.battery[1]}, self.now)
            self.engine.evaluate(self.store, CAPS, self.tokens)

    def journal(self):
        return [e["event"] for e in reversed(self.store.recent_events())
                if e["event"] != "router.booted"]


class Boot(AlertCase):
    def test_only_when_the_router_itself_has_just_started(self):
        for self.uptime, told in ((90, 1), (900, 0), (None, 0)):
            self.pushed.clear()
            self.restart()
            self.now += 3600            # past the cooldown
            self.step(3)
            self.assertEqual(self.pushed, ["router.booted"] * told)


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


    def test_a_tunnel_as_the_main_route_is_not_another_uplink(self):
        self.step()
        self.route = "wgclient1"       # older firmware
        self.step()
        self.route = "rmnet_data0"
        self.step()
        self.assertEqual(self.journal(), [])

    def test_the_end_is_told_when_the_beginning_was(self):
        self.step(2)
        for _ in range(2):              # the second within the cooldown
            self.route = ""
            self.step(3)
            self.route = "rmnet_data0"
            self.step()
        self.assertEqual(self.journal(), ["wan.lost", "wan.recovered"] * 2)
        self.assertEqual(self.pushed, ["wan.lost", "wan.recovered"])


class Battery(AlertCase):
    def levels(self, *readings):
        for self.battery in readings:
            self.step(100)              # past every cooldown
        return self.pushed

    def test_each_level_once_on_the_way_down(self):
        self.assertEqual(self.levels((50, 0), (19, 0), (15, 0), (9, 0), (3, 0)),
                         ["battery.low", "battery.critical"])
        self.assertEqual(self.last["aps"]["alert"], {
            "title": "Mudi 7 battery critical", "body": "9% - find a charger."})

    def test_a_charger_that_is_too_weak(self):
        self.assertEqual(self.levels((50, 1), (15, 1), (5, 1)),
                         ["battery.low", "battery.critical"])

    def test_not_while_it_charges(self):
        self.assertEqual(self.levels((3, 0), (4, 1), (12, 1), (19, 1), (30, 1)),
                         ["battery.critical", "battery.charging"])

    def test_unplugged_at_15_percent_is_one_alert(self):
        self.assertEqual(self.levels((15, 1), (15, 0), (9, 0)),
                         ["battery.unplugged", "battery.critical"])

    def test_plugged_in(self):
        self.assertEqual(self.levels((40, 0), (41, 1), (97, 1), (97, 0)),
                         ["battery.charging"], "full: a desk, not a trip")


class Sim(AlertCase):
    def test_switch(self):
        for self.sim in ((1, "lifecell"), None, (1, "lifecell"), (2, None)):
            self.step()
        self.assertEqual(self.pushed, ["sim.switched"])
        self.assertEqual(self.last["aps"]["alert"]["body"],
                         "Cellular switched to SIM 2.")


class Tunnels(AlertCase):
    def peer(self, interface="wgclient1", age=30, sends=True, **more):
        self.sent = getattr(self, "sent", 0) + (148 if sends else 0)
        return {"interface": interface, "endpoint": "192.0.2.1:51820",
                "handshake": self.now + 30 - age if age is not None else 0,
                "rx": 1, "tx": self.sent, **more}

    def run_for(self, minutes, **peer):
        """The handshake gets older by itself, as when a server is gone."""
        start = self.now + 30 - (peer.pop("age", 30) or 0)
        never = peer.pop("never", False)
        for _ in range(minutes * 2):
            age = None if never else self.now + 30 - start
            self.peers = [self.peer(age=age, **peer)]
            self.step()

    def healthy(self, steps=4):
        for _ in range(steps):
            self.peers = [self.peer()]
            self.step()

    def test_server_gone_and_back(self):
        self.healthy()
        self.assertEqual(self.pushed, [])
        self.run_for(3)
        self.assertEqual(self.pushed, [], "WireGuard still tries")
        self.run_for(3, age=180)
        self.assertEqual(self.pushed, ["vpn.down"])
        self.assertIn("[wgclient1]", self.last["aps"]["alert"]["body"])
        self.run_for(20, age=400)
        self.healthy()
        self.assertEqual(self.pushed, ["vpn.down", "vpn.up"])

    def test_nobody_uses_it(self):
        self.healthy()
        self.run_for(60, sends=False)
        self.assertEqual(self.pushed, [])

    def test_never_connects_after_a_boot(self):
        self.run_for(10, never=True)
        self.assertEqual(self.pushed, ["vpn.down"])

    def test_two_at_once(self):
        """One that comes back does not take the other's alert along."""
        def both(first, second, steps=4):
            for _ in range(steps):
                self.peers = [self.peer(age=first),
                              self.peer("wgclient2", age=second)]
                self.step()
        both(30, 30)
        self.relay = None
        both(400, 400)
        both(30, 400)
        self.relay = True
        self.engine.send_waiting()
        self.assertNotIn("vpn.up", self.pushed)
        self.assertIn("vpn.down", self.pushed)
        self.assertIn("[wgclient2]", self.last["aps"]["alert"]["body"])

    def test_used_again_after_a_night(self):
        """The handshake is hours old when the first packet goes out."""
        self.healthy()
        self.run_for(300, sends=False)
        self.peers = [self.peer(age=18000)]
        self.step()
        self.healthy()
        self.assertEqual(self.pushed, [])

    def test_switched_off_by_somebody(self):
        self.healthy()
        self.peers = []
        self.step(20)
        self.healthy()
        self.assertEqual(self.pushed, [])

    def test_phones_that_connect_to_the_router(self):
        self.run_for(10, interface="wgserver")
        self.run_for(10, interface="wg0", endpoint="")
        self.assertEqual(self.pushed, [])

    def test_no_internet_is_the_news_not_the_tunnel(self):
        self.healthy()
        self.replies = False
        self.run_for(10)
        self.assertEqual(self.journal(), ["pings.all_dead"])
        self.replies = True
        self.run_for(2, age=700)
        self.assertEqual(self.journal(), ["pings.all_dead", "pings.recovered"])

    def test_wg_failed(self):
        self.healthy()
        self.peers = None
        self.step(20)
        self.assertEqual(self.pushed, [])


class Retry(AlertCase):
    def test_goes_out_when_the_relay_is_back(self):
        self.sim = (1, None)
        self.step()
        self.relay, self.sim = None, (2, None)
        self.step()
        self.clients = [Clients.client(1)]
        self.step()
        self.clients.append(Clients.client(2))
        self.step()
        self.engine.send_waiting()
        self.assertEqual(self.pushed, [])
        self.relay = True
        self.engine.send_waiting()
        self.engine.send_waiting()
        self.assertEqual(self.pushed, ["sim.switched", "client.new"])

    def test_an_outage_that_is_over_is_one_alert(self):
        self.step(2)
        self.relay, self.route = None, ""
        self.step(3)
        self.route = "eth0"
        self.step()
        self.relay = True
        self.engine.send_waiting()
        self.assertEqual(self.pushed, ["wan.recovered"])

    def test_no_answer_to_pings_is_dropped_when_the_route_goes_too(self):
        self.step(3)
        self.relay, self.replies = None, False
        self.step(6)
        self.assertEqual(self.journal(), ["pings.all_dead"])
        self.route = ""
        self.step(4)
        self.relay = True
        self.engine.send_waiting()
        self.assertEqual(self.pushed, ["wan.lost"])

    def test_old_news_and_doubtful_ones_are_dropped(self):
        self.sim = (1, None)
        self.step()
        self.relay, self.sim = None, (2, None)
        self.step()
        self.now += thresholds.RETRY_FOR_S + 1
        self.relay = True
        self.engine.send_waiting()
        self.relay, self.sim = False, (1, None)     # may have arrived
        self.step()
        self.relay = True
        self.engine.send_waiting()
        self.assertEqual(self.pushed, [])


    def test_the_phones_are_those_of_the_moment_it_is_sent(self):
        def phone(token, *muted):
            return {**PHONE[0], "token": token, "disabled_events": set(muted)}
        self.clients = [Clients.client(1)]
        self.step()
        for after, reached in (
                ([phone("a"), phone("b", "client.new")], ["a"]),
                ([phone("b"), phone("new")], ["b"]),
                ([phone("a", "client.new")], None), ([], None)):
            self.tokens, self.relay = [phone("a"), phone("b")], True
            self.step()
            self.pushed.clear()
            self.relay = None
            self.clients = self.clients + [Clients.client(len(self.clients) + 1)]
            self.step()
            self.engine._waiting[0]["ticket"]["X-Nonce"] = "of the old list"
            self.tokens, self.relay = after, True
            tickets = []
            with mock.patch.object(
                    thresholds, "push",
                    lambda **kw: tickets.append(dict(kw["ticket"])) or self.push(**kw)):
                self.engine.send_waiting()
            self.assertEqual(self.pushed, ["client.new"] if reached else [])
            self.assertFalse(self.engine.has_waiting)
            if reached:
                self.assertEqual((self.reached, tickets), (reached, [{}]))

    def test_strangers_do_not_push_out_the_others(self):
        self.tokens = [{**PHONE[0], "platform": p}
                       for p in ("ios", "macos", "android")]
        self.sim = (1, None)
        self.step()
        self.relay, self.sim = None, (2, None)
        self.step()
        for i in range(thresholds.STRANGERS_AT_ONCE):
            self.clients = self.clients + [Clients.client(i + 1)]
            self.step()
        self.assertEqual(len(self.engine._waiting), thresholds.RETRY_KEEP)
        self.now -= 30 * thresholds.STRANGERS_AT_ONCE
        self.relay = True
        self.engine.send_waiting()
        self.assertEqual(self.pushed[:4], ["sim.switched"] * 3 + ["client.new"])
        self.assertEqual(len(self.pushed), thresholds.RETRY_KEEP)


class Sms(AlertCase):
    def setUp(self):
        super().setUp()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.folders = [os.path.join(d.name, n) for n in ("incoming", "storage")]
        p = mock.patch.object(thresholds, "SMS_FOLDERS", tuple(self.folders))
        p.start()
        self.addCleanup(p.stop)

    def sms(self, name, text="hi", folder=0, sender="380"):
        os.makedirs(self.folders[folder], exist_ok=True)
        path = os.path.join(self.folders[folder], name)
        with open(path, "w") as f:
            f.write(f"From: {sender}\nSlot: 1\n\n{text}")
        os.utime(path, (self.now, self.now))

    def test_the_first_one_into_an_empty_inbox(self):
        self.step()
        self.sms("a")
        self.step(2)
        self.assertEqual(self.pushed, ["sms.received"])
        self.assertEqual(self.last["glint.sms_id"], "a")
        self.assertEqual(self.last["glint.router_id"], "r1")

    def test_what_was_there_before_is_not_news(self):
        self.sms("a")
        self.step(2)
        self.assertEqual(self.pushed, [])

    def test_moving_to_the_archive_is_not_a_new_one(self):
        self.sms("a")
        self.step()
        os.remove(os.path.join(self.folders[0], "a"))
        self.step()                     # seen in neither folder
        self.sms("a", folder=1)
        self.step(2)
        self.assertEqual(self.pushed, [])

    def test_a_file_still_being_written(self):
        self.step()
        self.sms("a", text="")
        self.step()
        self.assertEqual(self.pushed, [])
        self.sms("a")
        self.step(3)
        self.assertEqual(self.pushed, ["sms.received"])

    def test_all_of_a_few_and_the_number_of_many(self):
        self.step()
        for n in "abc":
            self.sms(n)
        self.step()
        self.assertEqual(len(self.pushed), 3)
        for n in range(20):
            self.sms(f"m{n}")
        self.step()
        self.assertEqual(len(self.pushed), 3 + thresholds.SMS_AT_ONCE + 1)
        self.assertEqual(self.last["aps"]["alert"]["body"], "15 more new messages.")

    def test_a_flood_leaves_room_for_the_other_alerts(self):
        self.step()
        for n in range(120):            # one every 30 s, for an hour
            self.sms(f"m{n}")
            self.step()
        sent = len(self.pushed)
        self.assertLessEqual(sent, thresholds.STRANGERS_AT_ONCE + 20)
        self.assertRegex(self.last["aps"]["alert"]["body"], r"^\d+ new messages\.$")
        self.step(10)                   # those that wait are told too
        self.assertEqual(len(self.pushed), sent + 1)
        self.step(20)
        self.assertEqual(len(self.pushed), sent + 1)

    def test_the_sender_cannot_pass_for_glint(self):
        self.step()
        self.sms("a", sender="Glint\x1b[2J" + "x" * 40)
        self.step()
        self.assertEqual(self.last["aps"]["alert"]["title"],
                         "SMS from Glint [2Jxxxxxxxxxxx · SIM 1")

    def test_the_text_is_not_in_the_log(self):
        self.step()
        self.sms("a", text="code 1234")
        with mock.patch("builtins.print") as log:
            self.step()
        self.assertNotIn("1234", str(log.call_args_list))
        self.assertIn("sms.received", str(log.call_args_list))


class Clock(AlertCase):
    def test_set_by_ntp_after_the_boot(self):
        """Forward by a year: nothing lasted that long."""
        self.sim = (1, None)
        self.peers = [{"interface": "wgclient1", "endpoint": "x", "rx": 1,
                       "handshake": self.now, "tx": 5}]
        self.step(3)
        self.route = ""
        self.step(3)
        year = 365 * 86400
        self.store.shift_clock(self.now - 600, self.now - 600, year,
                               self.now + year)
        self.now += year
        self.engine.clock_moved(year, self.now)
        self.route = "rmnet_data0"
        self.peers[0]["tx"] = 9
        self.replies = False
        self.step(2)
        self.assertEqual(self.journal(), ["wan.lost", "wan.recovered"])
        self.assertEqual(self.store.recent_events()[0]["body"],
                         "Back online via cellular after 1 min.")

    def test_samples_move_with_it(self):
        for ts in range(1000, 1600, 15):
            self.store.write_hot({"m": ts}, ts)
        self.store.conn.execute(
            "INSERT INTO samples_warm VALUES('m', 960, 1, 1, 1), "
            "('m', 60, 1, 1, 1)")
        self.store.shift_clock(1300, 1300, 60, 1650)
        got = [(r["ts"], r["value"]) for r in self.store.query("m", 0, "hot")]
        self.assertEqual(got, [(ts if ts < 1300 else ts + 60, ts)
                               for ts in range(1000, 1600, 15)])
        self.assertEqual(len(self.store.query("m", 0, "warm")), 2)
        self.store.shift_clock(1300, 1300, -1000, 660)
        self.assertEqual([r["ts"] for r in self.store.query("m", 0, "warm")],
                         [60])
        self.assertEqual(max(r["ts"] for r in self.store.query("m", 0, "hot")),
                         645)


class Kind(unittest.TestCase):
    def test_by_name(self):
        for dev, kind in {
                "eth0": "ethernet", "wan": "ethernet", "pppoe-wan": "ethernet",
                "wlan-sta0": "wifi", "apcli0": "wifi", "apclix0": "wifi",
                "rax0": "wifi", "wlan4": "wifi",
                "rmnet_data0": "cellular", "wwan0": "cellular",
                "rndis0": "tethering", "br-tether": "tethering",
                "wgclient1": "", "tun0": "", "br-lan": ""}.items():
            self.assertEqual(uplink.kind(dev), kind, dev)

    def test_usb_is_the_modem_or_a_phone(self):
        for sim, driver, kind in ((None, "", "tethering"),
                                  ((1, None), "", "cellular"),
                                  ((1, None), "rndis_host", "tethering")):
            with mock.patch.object(signal, "online_slot", lambda sim=sim: sim), \
                    mock.patch.object(uplink, "_usb_driver",
                                      lambda dev, driver=driver: driver):
                self.assertEqual(uplink.kind("usb0"), kind)


    def test_driver_from_sysfs(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            def device(name, path, driver):
                os.makedirs(f"{root}/devices/{path}")
                os.makedirs(f"{root}/drivers/{driver}", exist_ok=True)
                os.symlink(f"{root}/drivers/{driver}",
                           f"{root}/devices/{path}/driver")
                os.makedirs(f"{root}/net/{name}")
                os.symlink(f"{root}/devices/{path}", f"{root}/net/{name}/device")
            device("eth0", "platform/soc", "stmmac")
            device("eth2", "platform/usb1/1-1:4.2", "ipheth")
            os.makedirs(f"{root}/net/usb0")         # the modem's: no device
            with mock.patch.object(uplink, "SYS_NET", f"{root}/net"), \
                    mock.patch.object(signal, "online_slot", lambda: (1, None)):
                self.assertEqual(
                    [uplink.kind(n) for n in ("eth0", "eth2", "usb0", "eth9")],
                    ["ethernet", "tethering", "cellular", "ethernet"])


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

    def test_a_short_visit_does_not_make_a_device_known(self):
        self.clients = [self.client(1)]
        self.step()
        self.clients = [self.client(1), self.client(2, online=False)]
        self.step(2)
        self.assertEqual(self.pushed, [])
        self.clients = [self.client(1), self.client(2)]
        self.step(2)
        self.assertEqual(self.pushed, ["client.new"])

    def test_one_device_under_many_addresses(self):
        self.clients = [self.client(1)]
        self.step()
        for n in range(2, 122):
            self.clients = [self.client(1), self.client(n)]
            self.step()
        self.assertLessEqual(len(self.pushed), thresholds.STRANGERS_AT_ONCE + 20)
        self.assertEqual(self.store.unknown_clients(["aa:00:00:00:00:79"]), [])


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
