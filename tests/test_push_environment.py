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
from glintd.apns import liveactivity, snapshot_pusher
from glintd.rpc import test_push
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


class Heartbeat(PushCase):
    def beat(self):
        d = daemon_mod.Daemon.__new__(daemon_mod.Daemon)
        d.store = self.store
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
