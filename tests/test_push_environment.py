"""Push routing and heartbeat rules.

Run from the directory that holds `glintd/`:

    python3 -m unittest discover -s glintd/tests -t .

A token is bound to one APNs host. Sent to the other one it comes back
as BadDeviceToken, the daemon deletes it, and the phone goes silent.
So every path that sends a push has to carry the token's environment,
and losing the last token must not look like the router going offline.
"""
import os
import tempfile
import time
import types
import unittest
from unittest import mock

from glintd import daemon as daemon_mod
from glintd.apns import liveactivity, recipients, snapshot_pusher
from glintd.rpc import shutdown_notify, test_push, tokens
from glintd.storage.store import Store

SCHEMA = os.path.join(os.path.dirname(daemon_mod.__file__),
                      "storage", "schema.sql")


class PushCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.store = Store(os.path.join(self._dir.name, "t.db"), SCHEMA)
        self.addCleanup(self.store.conn.close)
        self.sent = []

    def add(self, token, platform="ios", env=None, bundle="app"):
        self.store.conn.execute(
            "INSERT INTO push_tokens(token, platform, bundle_id, "
            "registered, environment) VALUES (?, ?, ?, ?, ?)",
            (token, platform, bundle, int(time.time()), env))

    def tokens(self):
        return {r["token"] for r in self.store.conn.execute(
            "SELECT token FROM push_tokens")}

    def apns(self, tokens, platform, bundle_id, event, payload,
             environment="production"):
        """Stand-in for relay + APNs: rejects a token that was sent to
        the wrong host, as Apple does. Token names start with the
        environment they belong to."""
        self.sent.append((environment, tuple(tokens)))
        dead = [t for t in tokens if not t.startswith(environment)]
        return len(dead) < len(tokens), dead


class AndroidToken(PushCase):
    """The relay sends to FCM what is registered as "android". Android
    apps up to 1.0.0 say "fcm": their tokens went to Apple, came back as
    BadDeviceToken and were deleted."""

    def platforms(self):
        return [r["platform"] for r in self.store.conn.execute(
            "SELECT platform FROM push_tokens ORDER BY token")]

    def test_an_old_app_is_understood(self):
        with mock.patch.object(tokens, "open_store", lambda: self.store):
            for token, platform in (("a", "fcm"), ("b", "android"), ("c", "ios")):
                reply = tokens.register_handle({
                    "token": token, "platform": platform, "bundle_id": "app",
                    "environment": "production"})
                self.assertTrue(reply["ok"])
        self.assertEqual(self.platforms(), ["android", "android", "ios"])

    def test_tokens_from_before_the_update_too(self):
        self.add("a", platform="fcm")
        self.add("b", platform="ios.liveactivity")
        again = Store(os.path.join(self._dir.name, "t.db"), SCHEMA)
        self.addCleanup(again.conn.close)
        self.assertEqual(self.platforms(), ["android", "ios.liveactivity"])


class SnapshotPush(PushCase):
    def push(self):
        la = types.SimpleNamespace(
            _content_state=lambda store, caps: {"wanKind": "cellular"},
            route_key=lambda store: ())
        pusher = snapshot_pusher.SnapshotPusher(la)
        with mock.patch.object(snapshot_pusher, "relay_push", self.apns):
            pusher.tick(self.store, None)

    def test_development_token_survives(self):
        self.add("development-1", env="development")
        self.push()
        self.assertEqual(self.tokens(), {"development-1"})

    def test_counts_devices_online(self):
        self.add("production-1")
        payloads = []

        def relay(tokens, platform, bundle_id, event, payload, environment):
            payloads.append(payload["glint.snapshot"])
            return True, []
        clients = [{"mac": "a", "online": True}, {"mac": "b", "online": False},
                   {"mac": "c", "online": True}]
        la = types.SimpleNamespace(
            _content_state=lambda store, caps: {"wanKind": "cellular"},
            route_key=lambda store: ())
        with mock.patch.object(snapshot_pusher, "relay_push", relay), \
                mock.patch.object(snapshot_pusher, "_clients_now", lambda: clients):
            snapshot_pusher.SnapshotPusher(la).tick(self.store, None)
        self.assertEqual(payloads[0]["clientsCount"], 2)

    def test_android_gets_it_too(self):
        self.add("production-a", platform="android")
        self.add("production-i", platform="ios")
        platforms = []
        la = types.SimpleNamespace(
            _content_state=lambda store, caps: {"wanKind": "cellular"},
            route_key=lambda store: ())
        with mock.patch.object(
                snapshot_pusher, "relay_push",
                lambda **kw: platforms.append(kw["platform"]) or (True, [])):
            snapshot_pusher.SnapshotPusher(la).tick(self.store, None)
        self.assertEqual(sorted(platforms), ["android", "ios"])

    def test_what_only_the_widgets_ask_for(self):
        """Measured and looked up for this push alone. A kill switch that
        is on must not be reported as off: the phone believes it."""
        self.add("production-1")
        self.store.write_hot({"battery.temp_c": 31.6})
        asked, payloads = [], []

        def push(state):
            la = types.SimpleNamespace(
                _content_state=lambda store, caps: dict(state),
                route_key=lambda store: (),
                kill_switch=lambda via: asked.append(via) or True)
            with mock.patch.object(
                    snapshot_pusher, "relay_push",
                    lambda **kw: payloads.append(
                        kw["payload"]["glint.snapshot"]) or (True, [])), \
                    mock.patch.object(snapshot_pusher.pings, "through",
                                      lambda via: 61):
                snapshot_pusher.SnapshotPusher(la).tick(self.store, None)
            return payloads[-1]

        through = push({"exitTunnel": "wgclient3"})
        self.assertEqual((through["tunnelPingMs"], through["tunnelKillswitch"],
                          through["batteryTempC"]), (61, True, 32))
        direct = push({"exitTunnel": None})
        self.assertEqual((direct["tunnelPingMs"], direct["tunnelKillswitch"]),
                         (None, False))
        self.assertEqual(asked, ["wgclient3"], "nothing to ask without one")

    def test_no_client_list_is_no_count(self):
        with mock.patch.object(snapshot_pusher, "_clients_now", lambda: []):
            self.assertIsNone(snapshot_pusher._clients_online())

    def test_environments_travel_separately(self):
        self.add("development-1", env="development")
        self.add("production-1", env="production")
        self.add("production-2", env=None)
        self.push()
        self.assertEqual(
            {(env, frozenset(t)) for env, t in self.sent},
            {("development", frozenset({"development-1"})),
             ("production", frozenset({"production-1", "production-2"}))})
        self.assertEqual(len(self.tokens()), 3)


class LiveActivityPush(PushCase):
    def test_development_token_survives(self):
        self.add("development-1", "ios.liveactivity", "development")
        self.add("production-1", "ios.liveactivity", "production")
        la = liveactivity.LiveActivityUpdater()
        with mock.patch.object(liveactivity, "relay_push", self.apns), \
                mock.patch.object(la, "_content_state", lambda *a: {}):
            la.tick(self.store, None)
        self.assertEqual(self.tokens(), {"development-1", "production-1"})


class TestPush(PushCase):
    def fire(self, relay):
        with mock.patch.object(test_push, "relay_push", relay), \
                mock.patch.object(test_push, "open_store",
                                  lambda: self.store):
            return test_push.handle({})

    def test_uses_environment(self):
        self.add("development-1", env="development")
        self.assertTrue(self.fire(self.apns)["ok"])

    def test_reports_failure(self):
        self.add("production-1")
        self.assertFalse(self.fire(lambda **kw: (False, []))["ok"])


class LiveActivityToken(PushCase):
    """It can only update its activity: an alert sent there is lost,
    and so is the token when Apple refuses it."""

    def test_gets_no_alerts(self):
        self.add("production-1")
        self.add("production-2", "ios.liveactivity")
        with mock.patch.object(shutdown_notify, "relay_push",
                               lambda **kw: self.apns(**kw)), \
                mock.patch.object(shutdown_notify, "open_store",
                                  lambda: self.store), \
                mock.patch.object(test_push, "relay_push", self.apns), \
                mock.patch.object(test_push, "open_store", lambda: self.store):
            shutdown_notify.main()
            test_push.handle({})
        self.assertEqual(self.sent, [("production", ("production-1",))] * 2)
        self.assertEqual([p["token"] for p in recipients.phones(self.store)],
                         ["production-1"])

    def test_muted(self):
        self.add("a"), self.add("b")
        self.store.conn.execute("UPDATE push_tokens SET disabled_events = "
                                "'x, wan.lost' WHERE token = 'a'")
        who = recipients.phones(self.store)
        self.assertEqual(recipients.batches(who, "wan.lost"),
                         {("ios", "app", "production"): ["b"]})
        self.assertEqual(recipients.batches(who, "wan"),
                         {("ios", "app", "production"): ["a", "b"]})


class Heartbeat(PushCase):
    def beat(self):
        d = daemon_mod.Daemon.__new__(daemon_mod.Daemon)
        d.store, d._relay_ok = self.store, None
        calls = []
        with mock.patch.object(
                daemon_mod, "relay_heartbeat",
                lambda roster: calls.append(roster) or True):
            d._send_heartbeat()
        return calls

    def test_sent_without_tokens(self):
        self.assertEqual(self.beat(), [[]])

    def test_carries_environment(self):
        self.add("development-1", env="development")
        roster, = self.beat()
        self.assertEqual(roster[0]["environment"], "development")


if __name__ == "__main__":
    unittest.main()
