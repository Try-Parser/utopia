"""Synthetic offline callback, subscription and durable recovery scenarios."""
import hashlib
import importlib
import json
from pathlib import Path
import socket
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
webhooks = importlib.import_module("teams_assistant.webhooks")
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.graph import ApiError

TENANT = "22222222-2222-4222-8222-222222222222"
USER = "33333333-3333-4333-8333-333333333333"
CLIENT = "11111111-1111-4111-8111-111111111111"
CALLBACK = "https://relay.example/teams/notifications"


class FakeGraph:
    def __init__(self):
        self.calls = []
        self.remote = []
        self.chat_rows = [{"id": "19:synthetic@thread.v2", "chatType": "oneOnOne"}]  # ai-department-allow: email (synthetic Teams ID)
        self.create_error = None
        self.create_errors = {}
        self.renew_error = None

    def chats(self):
        self.calls.append(("chats",))
        return self.chat_rows

    def get_chat(self, chat_id):
        self.calls.append(("get_chat", chat_id))
        return {"id": chat_id, "chatType": "group"}

    def create_subscription(self, resource, url, secret, expires, lifecycle):
        self.calls.append(("create", resource, url, secret, expires, lifecycle))
        if resource in self.create_errors:
            raise self.create_errors[resource]
        if self.create_error:
            raise self.create_error
        value = {"id": "sub-" + str(len(self.remote)), "resource": resource,
                 "notificationUrl": url, "applicationId": CLIENT, "creatorId": USER,
                 "expirationDateTime": expires}
        self.remote.append(value)
        return value

    def subscriptions(self):
        self.calls.append(("subscriptions",))
        return self.remote

    def renew_subscription(self, identity, expires):
        self.calls.append(("renew", identity, expires))
        for remote in self.remote:
            if remote["id"] == identity:
                remote["expirationDateTime"] = expires
        if self.renew_error:
            raise self.renew_error
        return {"id": identity, "expirationDateTime": expires}

    def delete_subscription(self, identity):
        self.calls.append(("delete", identity))
        self.remote = [row for row in self.remote if row["id"] != identity]


class FakeAssistant:
    user = USER

    def __init__(self):
        self.calls = []
        self.error = None
        self.message_errors = {}

    def poll_chats(self):
        raise AssertionError("Collection discovery was already performed by the webhook runtime")

    def poll_channels(self):
        raise AssertionError("Configured channels must be recovered by identifier")

    def resync_chat(self, chat_id):
        self.calls.append(("resync_chat", chat_id))

    def resync_channel(self, team_id, channel_id):
        self.calls.append(("resync_channel", team_id, channel_id))

    def accept_event(self, destination, message_id):
        self.calls.append(("event", destination, message_id))
        if message_id in self.message_errors:
            raise self.message_errors[message_id]
        if self.error:
            raise self.error


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.graph = FakeGraph()
        self.assistant = FakeAssistant()
        self.now = 1793232000.0
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.config = {"tenant_id": TENANT, "client_id": CLIENT,
                       "webhook": {"public_url": CALLBACK, "port": port}}

    def runtime(self, **kwargs):
        return webhooks.WebhookRuntime(self.config, self.graph, self.assistant,
                                       self.temporary.name, clock=lambda: self.now, **kwargs)

    def subscription(self, runtime, prefix="/chats/"):
        with runtime._db() as db:
            return dict(db.execute("SELECT * FROM subscriptions WHERE resource LIKE ?", (prefix + "%",)).fetchone())

    def event(self, row, **changes):
        value = {"subscriptionId": row["id"], "tenantId": TENANT, "clientState": row["secret"],
                 "changeType": "created", "resource": "chats('19:synthetic@thread.v2')/messages('123')"}  # ai-department-allow: email (synthetic Teams ID)
        value.update(changes)
        return {"value": [value]}

    def post(self, runtime, body=None, query="", content_type="application/json"):
        raw = json.dumps(body).encode() if body is not None else b""
        request = urllib.request.Request("http://127.0.0.1:" + str(runtime.server.server_port)
                                         + "/teams/notifications" + query,
                                         data=raw, headers={"Content-Type": content_type}, method="POST")
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def test_config_normalizes_setup_and_rejects_unsafe_urls(self):
        self.assertEqual(webhooks.validate_webhook({}), {"public_url": "", "port": 8791})
        self.assertEqual(webhooks.validate_webhook({"webhook": {"public_url": "https://Relay.Example"}})["public_url"],
                         "https://relay.example/")
        for url in ("http://relay.example/x", "https://127.0.0.1/x", "https://localhost/x", "https://relay.example/x?q=1",
                    "https://relay.example/x#f", "https://user:pass@relay.example/x",  # ai-department-allow: email (synthetic URL credentials)
                    "https://relay.example/a/../x", "https://relay.example/%2fx", "https://relay.example:444/x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                webhooks.validate_webhook({"webhook": {"public_url": url}})
        for port in (True, 80, 65536, "8791"):
            with self.assertRaises(ValueError):
                webhooks.validate_webhook({"webhook": {"port": port}})

    def test_versioned_routing_vectors_and_checksum(self):
        raw = (ROOT / "apps/teams-assistant/webhook.contract.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "607119f2f9da3d50e28ec065b269c9eea00cbdbcb870b3daee9bd29a9b068f72")
        contract = json.loads(raw)
        self.assertEqual(contract["version"], 1)
        for case in contract["cases"]:
            with self.subTest(resource=case["resource"]):
                if case.get("reject"):
                    with self.assertRaises(ValueError):
                        webhooks.notification_target(case["resource"], case["subscription"])
                else:
                    self.assertEqual(webhooks.notification_target(case["resource"], case["subscription"]),
                                     (case["destination"], case["message_id"]))

    def test_missing_url_never_starts_listener_or_calls_graph(self):
        self.config["webhook"] = {"mode": "manual", "port": self.config["webhook"]["port"]}
        runtime = self.runtime()
        self.assertEqual(runtime.status()["state"], "connection_required")
        with self.assertRaisesRegex(ValueError, "Connection required"):
            runtime.__enter__()
        self.assertFalse(runtime.path.exists())
        self.assertEqual(self.graph.calls, [])

    def test_resource_forms_map_only_to_the_subscribed_destination(self):
        subscription = "/chats/19%3Asynthetic%40thread.v2/messages"
        for resource in ("chats('19:synthetic@thread.v2')/messages('123')",  # ai-department-allow: email (synthetic Teams ID)
                         "/chats/19%3Asynthetic%40thread.v2/messages/123"):
            destination, message = webhooks.notification_target(resource, subscription)
            self.assertEqual(destination, {"kind": "chat", "chat_id": "19:synthetic@thread.v2"})  # ai-department-allow: email (synthetic Teams ID)
            self.assertEqual(message, "123")
        target, message = webhooks.notification_target("teams('team')/channels('channel')/messages('root')/replies('reply')",
                                                       "/teams/team/channels/channel/messages")
        self.assertEqual(target, {"kind": "channel", "team_id": "team", "channel_id": "channel", "parent_id": "root"})
        self.assertEqual(message, "reply")
        for resource in ("https://evil.example/chats/a/messages/b", "/chats/other/messages/123",
                         "/chats/a%2fb/messages/123", "/chats/%252e%252e/messages/1", "/chats/%00/messages/1",
                         "/chats/a/messages/1?x=2", "/chats/a/../messages/1", "/chats/a/messages%2f1", "/chats/%FF/messages/1"):
            with self.subTest(resource=resource), self.assertRaises((ValueError, UnicodeError)):
                webhooks.notification_target(resource, subscription)

    def test_receiver_validation_echo_and_durable_metadata_before_ack(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime)
            self.assertEqual(self.post(runtime, query="?validationToken=hello%20world"), (200, b"hello world"))
            self.assertEqual(self.post(runtime, query="?validationToken=one&validationToken=two")[0], 400)
            event = self.event(row)
            event["value"][0]["resourceData"] = {"body": "PRIVATE-BODY-NOT-RETAINED"}
            self.assertEqual(self.post(runtime, event)[0], 202)
            with runtime._db() as db:
                entries = db.execute("SELECT * FROM inbox").fetchall()
            self.assertEqual(len(entries), 1)
            self.assertNotIn("PRIVATE-BODY-NOT-RETAINED", runtime.path.read_bytes().decode(errors="ignore"))
            runtime.step()
            self.assertEqual(self.assistant.calls[-1][0], "event")
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_receiver_rejects_unknown_wrong_secret_tenant_and_resource_without_queueing(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime)
            for changes in ({"subscriptionId": "unknown"}, {"tenantId": CLIENT}, {"clientState": "wrong"},
                            {"clientState": 1}, {"resource": "/chats/other/messages/123"},
                            {"changeType": "deleted"}, {"lifecycleEvent": "execute"}):
                with self.subTest(changes=changes):
                    self.assertEqual(self.post(runtime, self.event(row, **changes))[0], 400)
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_oversized_and_invalid_http_payloads_do_not_enqueue(self):
        with self.runtime() as runtime:
            runtime.step()
            self.assertEqual(self.post(runtime, {"value": []})[0], 400)
            self.assertEqual(self.post(runtime, {"body": "x" * webhooks.MAX_BODY})[0], 413)
            self.assertEqual(self.post(runtime, {}, content_type="text/plain")[0], 415)
            with patch.object(runtime, "enqueue", side_effect=webhooks.sqlite3.OperationalError("fixture")):
                self.assertEqual(self.post(runtime, {"value": [{}]})[0], 503)

    def raw_request(self, runtime, request):
        with socket.create_connection(runtime.server.server_address, timeout=3) as connection:
            connection.sendall(request)
            response = bytearray()
            while True:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)
        return bytes(response).split(b"\r\n", 1)[0]

    def test_ambiguous_http_framing_and_unexpected_routes_never_enqueue(self):
        cases = (
            (b"POST /teams/notifications HTTP/1.0\r\nContent-Length: 2\r\nContent-Length: 2\r\n", 400),
            (b"POST /teams/notifications HTTP/1.0\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n", 400),
            (b"POST /teams/notifications HTTP/1.0\r\nContent-Length: invalid\r\n", 400),
            (b"POST /teams/notifications HTTP/1.0\r\nContent-Length: -1\r\n", 413),
            (b"POST /teams/notifications HTTP/1.0\r\n", 400),
            (b"POST /settings HTTP/1.0\r\nContent-Length: 2\r\n", 404),
            (b"GET /teams/notifications HTTP/1.0\r\n", 501),
        )
        with self.runtime() as runtime:
            for headers, expected in cases:
                with self.subTest(headers=headers):
                    response = self.raw_request(runtime, headers + b"Content-Type: application/json\r\n\r\n{}")
                    self.assertEqual(int(response.split()[1]), expected)
            self.assertEqual(runtime.status()["pending_events"], 0)
            self.assertEqual(self.assistant.calls, [])

    def test_invalid_event_rolls_back_entire_batch_and_receiver_recovers(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime)
            valid = self.event(row)["value"][0]
            invalid = {**valid, "clientState": "wrong"}
            self.assertEqual(self.post(runtime, {"value": [valid, invalid]})[0], 400)
            self.assertEqual(runtime.status()["pending_events"], 0)
            self.assertEqual(self.post(runtime, {"value": [valid]})[0], 202)
            runtime.step()
            self.assertEqual(sum(call[0] == "event" for call in self.assistant.calls), 1)

    def test_expired_retired_and_replaced_subscriptions_do_not_enqueue(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime)
            for changes in ({"expires": self.now - 301}, {"state": "retired"},
                            {"secret": "replacement-secret"}, {"id": "replacement-id"}):
                with self.subTest(changes=changes):
                    values = {**row, **changes}
                    with runtime._db() as db:
                        db.execute("UPDATE subscriptions SET id=?,secret=?,state=?,expires=? WHERE resource=?",
                                   (values["id"], values["secret"], values["state"], values["expires"], row["resource"]))
                    self.assertEqual(self.post(runtime, self.event(row))[0], 400)
                    self.assertEqual(runtime.status()["pending_events"], 0)

    def test_deep_json_is_rejected_and_does_not_disable_receiver(self):
        with self.runtime() as runtime:
            body = b"[" * 10000 + b"0" + b"]" * 10000
            request = (b"POST /teams/notifications HTTP/1.0\r\nContent-Type: application/json\r\nContent-Length: "
                       + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
            response = self.raw_request(runtime, request)
            self.assertEqual(response.split()[1], b"400")
            self.assertEqual(self.post(runtime, query="?validationToken=still-alive"), (200, b"still-alive"))
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_windows_receiver_claims_exclusive_socket_before_binding(self):
        with self.runtime() as runtime:
            receiver = object.__new__(type(runtime.server))
            calls = []
            receiver.socket = SimpleNamespace(setsockopt=lambda *args: calls.append(("option", *args)))
            receiver.allow_reuse_address = True
            with patch.object(webhooks, "platform", SimpleNamespace(system=lambda: "Windows"), create=True), \
                    patch.object(socket, "SO_EXCLUSIVEADDRUSE", 0x1234, create=True), \
                    patch.object(webhooks.HTTPServer, "server_bind", lambda server: calls.append(("bind", server.allow_reuse_address))):
                type(runtime.server).server_bind(receiver)
            self.assertEqual(calls, [("option", socket.SOL_SOCKET, 0x1234, 1), ("bind", False)])

    def test_windows_exclusive_socket_failure_never_binds(self):
        with self.runtime() as runtime:
            receiver = object.__new__(type(runtime.server))
            receiver.socket = SimpleNamespace(setsockopt=lambda *args: (_ for _ in ()).throw(OSError("fixture")))
            with patch.object(webhooks, "platform", SimpleNamespace(system=lambda: "Windows"), create=True), \
                    patch.object(socket, "SO_EXCLUSIVEADDRUSE", 0x1234, create=True), \
                    patch.object(webhooks.HTTPServer, "server_bind") as bind:
                with self.assertRaises(OSError):
                    type(runtime.server).server_bind(receiver)
                bind.assert_not_called()

    def test_daily_discovery_no_frequent_collection_scans_and_renewal(self):
        with self.runtime() as runtime:
            runtime.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 2)
            self.assertEqual(self.assistant.calls, [("resync_chat", "19:synthetic@thread.v2")])  # ai-department-allow: email (synthetic Teams ID)
            for _ in range(10):
                self.now += 30
                runtime.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "chats"]), 1)
            self.assertEqual(len(self.assistant.calls), 1)
            self.now += 86400
            runtime.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "chats"]), 2)
            self.now += 83000
            runtime.step()
            self.assertTrue(any(c[0] == "renew" for c in self.graph.calls))

    def test_new_chat_and_channel_events_are_targeted(self):
        self.config["channels"] = [{"team_id": "team", "channel_id": "channel"}]
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime, "/users/")
            runtime.enqueue(self.event(row, resource="chats('new-chat')"))
            runtime.step()
            self.assertIn(("resync_chat", "new-chat"), self.assistant.calls)
            runtime.enqueue(self.event(row, resource="chats('new-chat')"))
            runtime.step()
            self.assertEqual(self.assistant.calls.count(("resync_chat", "new-chat")), 1)
            row = self.subscription(runtime, "/teams/")
            runtime.enqueue(self.event(row, resource="teams('team')/channels('channel')/messages('parent')/replies('reply')"))
            runtime.step()
            self.assertEqual(self.assistant.calls[-1], ("event", {"kind": "channel", "team_id": "team",
                                                               "channel_id": "channel", "parent_id": "parent"}, "reply"))
            self.assertFalse(any(c[0].startswith("poll_") for c in self.assistant.calls))

    def test_restart_reuses_persisted_discovery_including_event_discovered_chats(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime, "/users/")
            runtime.enqueue(self.event(row, resource="chats('new-chat')"))
            runtime.step()
        self.graph.chat_rows = []
        self.assistant.calls.clear()
        with self.runtime() as restarted:
            restarted.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "chats"]), 1)
            self.assertIn(("resync_chat", "new-chat"), self.assistant.calls)
            self.assertIn(("resync_chat", "19:synthetic@thread.v2"), self.assistant.calls)  # ai-department-allow: email (synthetic Teams ID)
            self.now += 86400
            self.assistant.calls.clear()
            restarted.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "chats"]), 2)
            self.assertEqual(self.assistant.calls, [])

    def test_durable_queue_survives_restart_and_duplicate_callback_deduplicates(self):
        with self.runtime() as runtime:
            runtime.step()
            event = self.event(self.subscription(runtime))
            runtime.enqueue(event)
            runtime.enqueue(event)
            self.assertEqual(runtime.status()["pending_events"], 1)
        with self.runtime() as restarted:
            restarted.step()
            self.assertEqual(restarted.status()["pending_events"], 0)
        self.assertEqual(len([c for c in self.assistant.calls if c[0] == "event"]), 1)
        self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 2)

    def test_failed_intake_retained_and_retried_with_backoff(self):
        with self.runtime() as runtime:
            runtime.step()
            runtime.enqueue(self.event(self.subscription(runtime)))
            self.assistant.error = ApiError("fixture error", status=429, retry_after=180)
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 1)
            self.assertEqual(runtime.status()["state"], "failed")
            self.now += 60
            runtime.step()
            self.assertEqual(len([c for c in self.assistant.calls if c[0] == "event"]), 1)
            self.now += 120
            self.assistant.error = None
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_lifecycle_removed_recreates_once_and_renews_targeted_recovery(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime)
            runtime.enqueue(self.event(row, lifecycleEvent="reauthorizationRequired"))
            runtime.step()
            self.assertTrue(any(c[0] == "renew" for c in self.graph.calls))
            self.assertIn(("resync_chat", "19:synthetic@thread.v2"), self.assistant.calls)  # ai-department-allow: email (synthetic Teams ID)
            runtime.enqueue(self.event(row, lifecycleEvent="subscriptionRemoved"))
            runtime.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 3)

    def test_ambiguous_create_never_blindly_posts_again_and_reconciles_owner(self):
        resource = "/chats/19%3Asynthetic%40thread.v2/messages"
        self.graph.create_errors[resource] = ApiError("unknown", uncertain=True)
        with self.runtime() as runtime:
            runtime.step()
            self.assertIn("unknown", runtime.status()["error"])
            self.graph.create_errors.clear()
            self.now += 60
            runtime.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 2)

            self.assertEqual(len([c for c in self.graph.calls if c[0] == "chats"]), 1)
            with runtime._db() as db:
                row = dict(db.execute("SELECT * FROM subscriptions WHERE state='uncertain'").fetchone())
            remote = {"id": "reconciled", "resource": row["resource"], "notificationUrl": CALLBACK,
                      "applicationId": CLIENT, "creatorId": "someone-else", "expirationDateTime": webhooks._utc(self.now + 86400)}
            self.graph.remote.append(remote)
            self.now += 120
            runtime.step()
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 2)
            remote["creatorId"] = USER
            self.now += 240
            runtime.step()
            self.assertIsNone(runtime.error)
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 2)

    def test_edit_during_message_read_survives_ack_and_restart(self):
        with self.runtime() as runtime:
            runtime.step()
            subscription = self.subscription(runtime)
            runtime.enqueue(self.event(subscription))
            def edit_after_read(destination, message_id):
                runtime.enqueue(self.event(subscription, changeType="updated"))
            with patch.object(self.assistant, "accept_event", side_effect=edit_after_read):
                runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 1)
        with self.runtime() as restarted:
            restarted.step()
            restarted.step()
            self.assertEqual([call[2] for call in self.assistant.calls if call[0] == "event"], ["123"])
            self.assertEqual(restarted.status()["pending_events"], 0)

    def test_edit_during_a_missing_message_read_survives_404(self):
        with self.runtime() as runtime:
            runtime.step()
            subscription = self.subscription(runtime)
            runtime.enqueue(self.event(subscription))
            def edit_during_read(destination, message_id):
                runtime.enqueue(self.event(subscription, changeType="updated"))
                raise ApiError("Old revision unavailable", status=404)
            with patch.object(self.assistant, "accept_event", side_effect=edit_during_read):
                runtime.step()
            runtime.step()
            self.assertEqual([call[2] for call in self.assistant.calls if call[0] == "event"], ["123"])

    def test_duplicate_batch_at_capacity_preserves_retry_delay(self):
        with self.runtime() as runtime, patch.object(webhooks, "MAX_INBOX", 1):
            runtime.step()
            row = self.subscription(runtime)
            event = self.event(row)["value"][0]
            self.assistant.error = ApiError("Temporary failure", status=503)
            runtime.enqueue({"value": [event]})
            runtime.step()
            self.assertEqual(self.post(runtime, {"value": [event, event]})[0], 202)
            other = {**event, "resource": event["resource"].replace("123", "456")}
            self.assertEqual(self.post(runtime, {"value": [event, other]})[0], 503)
            self.assistant.error = None
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 1)
            self.now += 60
            runtime.step()
            self.assertEqual([call[2] for call in self.assistant.calls if call[0] == "event"], ["123", "123"])

    def test_removed_watch_catchup_survives_replacement_failure_and_restart(self):
        with self.runtime() as runtime:
            runtime.step()
            old = self.subscription(runtime)
            runtime.enqueue(self.event(old, lifecycleEvent="subscriptionRemoved"))
            self.graph.create_errors[old["resource"]] = ApiError("Watch unavailable", status=503)
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 1)
        with self.runtime() as restarted:
            self.graph.create_errors.clear()
            self.now += 60
            # Simulate a failed Graph read even during startup's separate missed-message scan.
            with patch.object(self.assistant, "resync_chat", side_effect=ApiError("Scan unavailable")):
                restarted.step()
            self.assertNotEqual(self.subscription(restarted)["id"], old["id"])
            self.assertEqual(restarted.status()["pending_events"], 1)
            self.now += 120
            restarted.step()
            self.assertEqual(restarted.status()["pending_events"], 0)
            self.assertEqual(len([c for c in self.graph.calls if c[:2] == ("create", old["resource"])]), 3)

    def test_new_chat_catchup_retries_redacted_scan_failure(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime, "/users/")
            runtime.enqueue(self.event(row, resource="chats('new-chat')"))
            self.assistant.errors = {"chat:new-chat": "Chat scan unavailable; scan boundary retained"}
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 1)
            self.now += 60
            self.assistant.errors.clear()
            runtime.step()
            self.assertEqual(self.assistant.calls.count(("resync_chat", "new-chat")), 2)
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_queue_limit_fails_without_partial_acceptance(self):
        with self.runtime() as runtime:
            runtime.step()
            event = self.event(self.subscription(runtime))
            with patch.object(webhooks, "MAX_INBOX", 0):
                self.assertEqual(self.post(runtime, event)[0], 503)
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_uncertain_renewal_reconciles_before_any_further_patch(self):
        with self.runtime() as runtime:
            runtime.step()
            row = self.subscription(runtime)
            self.now += 2 * 86400 - 1800
            self.graph.renew_error = ApiError("unknown renewal", uncertain=True)
            runtime.step()
            self.assertTrue(runtime.error)
            self.graph.renew_error = None
            self.now += 60
            runtime.step()
            # One unknown renewal was reconciled from Graph; the other due
            # subscription was renewed normally. No repeated PATCH of row ID.
            self.assertEqual(len([c for c in self.graph.calls if c[:2] == ("renew", row["id"])]), 1)
            self.assertTrue(any(c[0] == "subscriptions" for c in self.graph.calls))

    def test_subscription_cap_is_enforced_for_event_driven_new_chats(self):
        with self.runtime() as runtime:
            runtime.step()
            with patch.object(webhooks, "MAX_SUBSCRIPTIONS", 2):
                with self.assertRaisesRegex(ValueError, "limit reached"):
                    runtime._ensure("/chats/third/messages")

    def test_inaccessible_subscription_never_starves_healthy_events_and_backoff_survives_restarts(self):
        obsolete = "/chats/obsolete/messages"
        self.graph.create_errors[obsolete] = ApiError("fixture forbidden", status=403)
        with self.runtime() as runtime:
            runtime.step()
            healthy = self.subscription(runtime)
            runtime._register(obsolete)
            runtime.enqueue(self.event(healthy))
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 0)
            self.assertEqual(runtime.status()["state"], "failed")
            self.assertEqual(runtime.status()["degraded_subscriptions"], 1)
            with runtime._db() as db:
                row = dict(db.execute("SELECT * FROM subscriptions WHERE resource=?", (obsolete,)).fetchone())
            self.assertEqual(row["next_attempt"], self.now + 86400)
            for i in range(10):
                self.now += 60
                runtime.enqueue(self.event(healthy, resource="/chats/19%3Asynthetic%40thread.v2/messages/" + str(200 + i)))
                runtime.step()
                self.assertEqual(runtime.status()["pending_events"], 0)
            self.assertEqual(len([c for c in self.graph.calls if c[:2] == ("create", obsolete)]), 1)
        for i in range(2):
            with self.runtime() as restarted:
                self.assertEqual(restarted.status()["degraded_subscriptions"], 1)
                restarted.enqueue(self.event(healthy, resource="/chats/19%3Asynthetic%40thread.v2/messages/" + str(300 + i)))
                restarted.step()
                self.assertEqual(restarted.status()["pending_events"], 0)
                self.assertEqual(restarted.status()["state"], "failed")
                self.assertEqual(len([c for c in self.graph.calls if c[:2] == ("create", obsolete)]), 1)
        with self.runtime() as restarted:
            self.now += 86400
            restarted.step()
            with restarted._db() as db:
                row = db.execute("SELECT state,last_error FROM subscriptions WHERE resource=?", (obsolete,)).fetchone()
            self.assertEqual(tuple(row), ("retired", None))
            self.assertEqual(restarted.status()["degraded_subscriptions"], 0)
            self.assertEqual(len([c for c in self.graph.calls if c[:2] == ("create", obsolete)]), 1)

    def test_failed_or_deleted_message_does_not_delay_an_unrelated_event_in_same_batch(self):
        with self.runtime() as runtime:
            runtime.step()
            healthy = self.subscription(runtime)
            self.assistant.message_errors["missing"] = ApiError("fixture gone", status=404)
            self.assistant.message_errors["unavailable"] = ApiError("fixture unavailable", status=503)
            for identity in ("missing", "unavailable", "healthy"):
                runtime.enqueue(self.event(healthy, resource="/chats/19%3Asynthetic%40thread.v2/messages/" + identity))
                self.now += 1
            runtime.step()
            self.assertEqual([c[2] for c in self.assistant.calls if c[0] == "event"], ["missing", "unavailable", "healthy"])
            with runtime._db() as db:
                remaining = db.execute("SELECT message_id,attempts,next_attempt FROM inbox").fetchall()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["message_id"], "unavailable")
            self.assertEqual(remaining[0]["attempts"], 1)
            self.assertGreaterEqual(remaining[0]["next_attempt"], self.now + 60)
            self.assertEqual(runtime.status()["state"], "failed")
            runtime.enqueue(self.event(healthy, resource="/chats/19%3Asynthetic%40thread.v2/messages/new-healthy"))
            runtime.step()
            self.assertEqual(self.assistant.calls[-1][2], "new-healthy")

    def test_edit_during_failing_lookup_keeps_the_retry_delay(self):
        with self.runtime() as runtime:
            runtime.step()
            sub = self.subscription(runtime)
            runtime.enqueue(self.event(sub))
            lookups = []
            def failing(destination, message_id):
                lookups.append(message_id)
                runtime.enqueue(self.event(sub, changeType="updated"))
                raise ApiError("fixture unavailable", status=503)
            with patch.object(self.assistant, "accept_event", side_effect=failing):
                for _ in range(5):
                    runtime.step()
            self.assertEqual(len(lookups), 1)
            with runtime._db() as db:
                row = db.execute("SELECT attempts,next_attempt,revision FROM inbox").fetchone()
            self.assertGreaterEqual(row["attempts"], 1)
            self.assertGreaterEqual(row["next_attempt"], self.now + 60)
            self.assertGreaterEqual(row["revision"], 1)
            self.now += 59
            with patch.object(self.assistant, "accept_event", side_effect=failing):
                runtime.step()
            self.assertEqual(len(lookups), 1)
            self.now += 1
            with patch.object(self.assistant, "accept_event") as accepted:
                runtime.step()
            accepted.assert_called_once()
            self.assertEqual(runtime.status()["pending_events"], 0)

    def test_global_retry_after_still_stops_resource_management_and_intake(self):
        resource = "/chats/throttled/messages"
        with self.runtime() as runtime:
            runtime.step()
            healthy = self.subscription(runtime)
            runtime._register(resource)
            self.graph.create_errors[resource] = ApiError("fixture throttle", status=429, retry_after=180)
            runtime.enqueue(self.event(healthy))
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 1)
            count = len(self.graph.calls)
            self.now += 179
            runtime.step()
            self.assertEqual(len(self.graph.calls), count)
            self.assertFalse(any(c[0] == "event" for c in self.assistant.calls))
            self.now += 1
            self.graph.create_errors.clear()
            runtime.step()
            self.assertEqual(runtime.status()["pending_events"], 0)
            self.assertIsNone(runtime.error)

    def test_notification_schema_upgrade_preserves_legacy_subscription_metadata(self):
        path = Path(self.temporary.name) / "notifications.sqlite3"
        with webhooks.sqlite3.connect(path) as db:
            db.execute("CREATE TABLE subscriptions(resource TEXT PRIMARY KEY,id TEXT UNIQUE,secret TEXT NOT NULL,expires REAL NOT NULL DEFAULT 0,state TEXT NOT NULL,attempted REAL NOT NULL)")
            db.execute("INSERT INTO subscriptions VALUES(?,NULL,?,0,'new',0)", ("/chats/legacy/messages", "synthetic-state-" + "x" * 32))
            db.execute("UPDATE subscriptions SET id='legacy-watch'")
            db.execute("""CREATE TABLE inbox(key TEXT PRIMARY KEY,subscription TEXT,destination TEXT,
                message_id TEXT,lifecycle TEXT,created REAL,next_attempt REAL,attempts INTEGER)""")
            db.execute("INSERT INTO inbox VALUES('pending','legacy-watch','{}','','subscriptionRemoved',1,99,3)")
        db.close()
        connect = webhooks.sqlite3.connect
        def interrupt_backfill(*args, **kwargs):
            connection = connect(*args, **kwargs)
            def authorize(action, table, column, database, trigger):
                if (action, table, column) == (webhooks.sqlite3.SQLITE_UPDATE, "inbox", "recovery_resource"):
                    return webhooks.sqlite3.SQLITE_DENY
                return webhooks.sqlite3.SQLITE_OK
            connection.set_authorizer(authorize)
            return connection
        with patch.object(webhooks.sqlite3, "connect", side_effect=interrupt_backfill):
            with self.assertRaises(webhooks.sqlite3.DatabaseError):
                self.runtime()._setup()
        with self.runtime() as runtime:
            with runtime._db() as db:
                row = dict(db.execute("SELECT * FROM subscriptions WHERE resource='/chats/legacy/messages'").fetchone())
                pending = db.execute("SELECT revision,recovery_resource,next_attempt,attempts FROM inbox").fetchone()
                self.assertEqual(tuple(pending), (0, "/chats/legacy/messages", 99, 3))
            self.assertEqual((row["next_attempt"], row["failures"], row["last_error"]), (0, 0, None))
            self.assertEqual(row["secret"], "synthetic-state-" + "x" * 32)

    def test_identity_changes_fail_closed(self):
        with self.runtime() as runtime:
            runtime.step()
        self.config["client_id"] = TENANT
        with self.assertRaisesRegex(ValueError, "another account"):
            self.runtime().__enter__()

    def relay_factory(self, *, failure=False):
        test = self

        class Relay:
            def __init__(self, directory):
                self.closed = False
                self.running = False
                test.relay_instance = self

            def start(self, port):
                # The tunnel must never expose an existing arbitrary service.
                with socket.create_connection(("127.0.0.1", port), timeout=2):
                    pass
                self.running = True
                if failure:
                    raise webhooks.RelayError("synthetic relay failure")
                return "https://synthetic-new-tunnel.trycloudflare.com/teams/notifications"

            def alive(self):
                return self.running and not self.closed

            def close(self):
                self.closed = True
                self.running = False

        return Relay

    def test_delivery_mode_preserves_manual_urls_and_empty_defaults_to_automatic(self):
        self.assertEqual(webhooks.delivery_mode({}), "automatic")
        self.assertEqual(webhooks.delivery_mode(self.config), "manual")
        self.assertEqual(webhooks.delivery_mode({"webhook": {"mode": "automatic", "public_url": CALLBACK}}), "automatic")
        self.assertEqual(webhooks.delivery_mode({"webhook": {"mode": "manual"}}), "manual")
        with self.assertRaises(ValueError):
            webhooks.delivery_mode({"webhook": {"mode": "other"}})

    def test_automatic_starts_only_after_owned_receiver_bind_and_stops_on_exit(self):
        self.config["webhook"].update(mode="automatic", public_url="")
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            self.assertTrue(self.relay_instance.running)
            runtime.step()
            self.assertEqual(runtime.status()["state"], "running")
            self.assertTrue(all(c[2].endswith(".trycloudflare.com/teams/notifications") for c in self.graph.calls if c[0] == "create"))
        self.assertTrue(self.relay_instance.closed)

    def test_occupied_port_never_launches_relay_or_exposes_other_service(self):
        self.config["webhook"].update(mode="automatic", public_url="")
        from unittest.mock import Mock
        relay_factory = Mock()
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", self.config["webhook"]["port"]))
            occupied.listen(1)
            with self.assertRaisesRegex(ValueError, "port"):
                self.runtime(relay_factory=relay_factory).__enter__()
        relay_factory.assert_not_called()
        self.assertEqual(self.graph.calls, [])

    def test_relay_setup_failure_closes_receiver_and_owned_relay(self):
        self.config["webhook"].update(mode="automatic", public_url="")
        runtime = self.runtime(relay_factory=self.relay_factory(failure=True))
        with self.assertRaises(webhooks.RelayError):
            runtime.__enter__()
        self.assertTrue(self.relay_instance.closed)
        self.assertIsNone(runtime.server)
        self.assertEqual(self.graph.calls, [])

    def test_relay_exit_never_reports_listening_or_does_more_graph_work(self):
        self.config["webhook"].update(mode="automatic", public_url="")
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            runtime.step()
            count = len(self.graph.calls)
            self.relay_instance.running = False
            runtime.step()
            self.assertEqual(runtime.status()["state"], "relay_failed")
            self.assertTrue(runtime.status()["error"])
            self.assertEqual(len(self.graph.calls), count)

    def test_living_relay_reconnect_triggers_one_targeted_catchup_without_polling(self):
        self.config['webhook'].update(mode='automatic',public_url='')
        phases=[]
        with self.runtime(relay_factory=self.relay_factory(),progress_callback=phases.append) as runtime:
            health={'state':'connected','generation':0,'disconnected_seconds':0}
            self.relay_instance.connection_status=lambda:dict(health)
            runtime.step()
            self.assistant.calls.clear();before=len(self.graph.calls)
            health.update(state='disconnected',disconnected_seconds=10)
            runtime.step()
            self.assertEqual(runtime.status()['state'],'disconnected')
            self.assertEqual(len(self.graph.calls),before)
            health.update(state='connected',generation=1,disconnected_seconds=0)
            runtime.step()
            self.assertEqual(len(self.assistant.calls),1)
            runtime.step();runtime.step()
            self.assertEqual(len(self.assistant.calls),1)
            self.assertIn('disconnected',phases);self.assertIn('recovering',phases)
            self.assertEqual(phases[-1],'listening')

    def test_failed_catchup_retries_only_failed_target_with_backoff(self):
        with self.runtime() as runtime:
            self.assistant.errors={'chat:19:synthetic@thread.v2':'Scan unavailable'}  # ai-department-allow: email (synthetic Teams ID)
            runtime.step()
            self.assertEqual(runtime.status()['pending_recovery'],1)
            before=len(self.assistant.calls)
            runtime.step()
            self.assertEqual(len(self.assistant.calls),before)
            self.now+=5;self.assistant.errors={}
            runtime.step()
            self.assertEqual(runtime.status()['pending_recovery'],0)
            self.assertEqual(len(self.assistant.calls),before+1)
            runtime.step();self.assertEqual(len(self.assistant.calls),before+1)

    def test_reconnect_retains_deferred_renewal_target_until_one_successful_catchup(self):
        self.config['webhook'].update(mode='automatic',public_url='')
        self.graph.chat_rows.append({'id':'healthy-chat','chatType':'oneOnOne'})
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            health={'state':'connected','generation':0,'disconnected_seconds':0}
            self.relay_instance.connection_status=lambda:dict(health)
            runtime.step();self.assistant.calls.clear();self.graph.calls.clear()
            target=self.subscription(runtime)
            with runtime._db() as db:
                db.execute('UPDATE subscriptions SET expires=? WHERE resource=?',(self.now+100,target['resource']))
            self.graph.renew_error=ApiError('temporary renewal outage',status=503)
            health.update(state='disconnected',disconnected_seconds=10)
            runtime.step()
            health.update(state='connected',generation=1,disconnected_seconds=0)
            runtime.step()
            self.assertEqual(runtime.status()['pending_recovery'],1)
            self.assertNotIn(('resync_chat','19:synthetic@thread.v2'),self.assistant.calls)  # ai-department-allow: email (synthetic Teams ID)
            self.assertEqual(self.assistant.calls,[('resync_chat','healthy-chat')])
            self.graph.renew_error=None
            self.now+=30;runtime.step()
            self.assertEqual(self.assistant.calls,[('resync_chat','healthy-chat')])
            self.now+=31;runtime.step()
            self.assertEqual(runtime.status()['pending_recovery'],0)
            self.assertEqual(self.assistant.calls.count(('resync_chat','19:synthetic@thread.v2')),1)  # ai-department-allow: email (synthetic Teams ID)
            self.assertEqual(self.assistant.calls.count(('resync_chat','healthy-chat')),1)
            runtime.step();self.now+=600;runtime.step()
            self.assertEqual(len(self.assistant.calls),2)
            self.assertFalse(any(call[0]=='chats' for call in self.graph.calls))

    def test_deferred_recovery_target_retired_before_renewal_is_not_scanned(self):
        with self.runtime() as runtime:
            runtime.step();self.assistant.calls.clear()
            target=self.subscription(runtime)
            with runtime._db() as db:
                db.execute('UPDATE subscriptions SET next_attempt=? WHERE resource=?',(self.now+60,target['resource']))
            runtime._initial_resync=True;runtime.step()
            self.assertEqual(runtime.status()['pending_recovery'],1)
            with runtime._db() as db:
                db.execute("UPDATE subscriptions SET state='retired' WHERE resource=?",(target['resource'],))
            self.now+=61;runtime.step()
            self.assertEqual(runtime.status()['pending_recovery'],0)
            self.assertEqual(self.assistant.calls,[])

    def test_callback_rotation_deletes_only_verified_previous_subscriptions_before_recreating(self):
        with self.runtime() as runtime:
            runtime.step()
            with runtime._db() as db:
                secrets_before = {row[0]: row[1] for row in db.execute("SELECT resource,secret FROM subscriptions")}
        self.graph.remote.append({"id": "unrelated", "resource": "/chats/foreign/messages",
                                  "notificationUrl": "https://other.example/callback", "applicationId": CLIENT,
                                  "creatorId": USER, "expirationDateTime": webhooks._utc(self.now + 86400)})
        self.config["webhook"].update(mode="automatic", public_url="")
        self.graph.calls.clear()
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            runtime.step()
            actions = [c[0] for c in self.graph.calls]
            self.assertEqual(actions[:3], ["subscriptions", "delete", "delete"])
            self.assertEqual(len([c for c in self.graph.calls if c[0] == "create"]), 2)
            self.assertTrue(any(row["id"] == "unrelated" for row in self.graph.remote))
            self.assertNotIn(("delete", "unrelated"), self.graph.calls)
            with runtime._db() as db:
                secrets_after = {row[0]: row[1] for row in db.execute("SELECT resource,secret FROM subscriptions")}
            self.assertEqual(secrets_before.keys(), secrets_after.keys())
            self.assertTrue(all(secrets_before[key] != secrets_after[key] for key in secrets_before))

    def test_callback_rotation_unknown_creation_stays_held_without_duplicate_post(self):
        resource = "/chats/19%3Asynthetic%40thread.v2/messages"
        self.graph.create_errors[resource] = ApiError("unknown", uncertain=True)
        with self.runtime() as runtime:
            runtime.step()
        self.config["webhook"].update(mode="automatic", public_url="")
        self.graph.calls.clear()
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            self.assertTrue(runtime.server)
            self.assertFalse(self.relay_instance.closed)
            self.assertIn(resource,runtime._pending_callbacks())
        self.assertFalse(any(c[0] == "create" for c in self.graph.calls))
        self.now += 4 * 86400
        self.graph.create_errors.clear()
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            runtime.step()
            # Age alone cannot release the unknown. This legacy fake has no
            # authenticated owner proof; dedicated recovery tests provide it.
            self.assertFalse(any(c[0]=='create' and c[1]==resource for c in self.graph.calls))
            self.assertIn(resource,runtime._pending_callbacks())

    def test_callback_rotation_refuses_an_id_whose_remote_ownership_changed(self):
        with self.runtime() as runtime:
            runtime.step()
        self.graph.remote[0]["creatorId"] = "someone-else"
        self.config["webhook"].update(mode="automatic", public_url="")
        self.graph.calls.clear()
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            self.assertTrue(runtime.server)
            self.assertTrue(runtime._pending_callbacks())
            self.assertFalse(self.relay_instance.closed)
            self.assertFalse(any(c[0]=='delete' and c[1]==self.graph.remote[0]['id'] for c in self.graph.calls))

    def test_rotation_preserves_retired_chats_and_channels_until_authenticated_rediscovery(self):
        chat = self.graph.chat_rows[0].copy()
        self.config["channels"] = [{"team_id": "team", "channel_id": "channel"}]
        with self.runtime() as runtime:
            runtime.step()
            self.graph.chat_rows = []
            self.config["channels"] = []
            self.now += 86400
            runtime.step()
            with runtime._db() as db:
                retired = {r[0] for r in db.execute("SELECT resource FROM subscriptions WHERE state='retired'")}
            self.assertEqual(len(retired), 2)
        self.config["webhook"].update(mode="automatic", public_url="")
        self.graph.calls.clear()
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            runtime.step()
            self.assertFalse(any(c[0] == "chats" for c in self.graph.calls))
            self.assertFalse(any(c[0] == "create" and c[1] in retired for c in self.graph.calls))
            with runtime._db() as db:
                self.assertEqual({r[0] for r in db.execute("SELECT resource FROM subscriptions WHERE state='retired'")}, retired)
                self.assertTrue(all(r[0] is None for r in db.execute("SELECT id FROM subscriptions WHERE state='retired'")))
            self.graph.chat_rows = [chat]
            self.config["channels"] = [{"team_id": "team", "channel_id": "channel"}]
            self.now += 86400
            runtime.step()
            self.assertEqual({c[1] for c in self.graph.calls if c[0] == "create" and c[1] in retired}, retired)

    def test_interrupted_retired_deletion_retains_retirement_on_retry(self):
        with self.runtime() as runtime:
            runtime.step()
            with runtime._db() as db:
                row = dict(db.execute("SELECT * FROM subscriptions WHERE resource LIKE '/chats/%'").fetchone())
                db.execute("UPDATE subscriptions SET state='retired' WHERE resource=?", (row["resource"],))
        self.config["webhook"].update(mode="automatic", public_url="")
        with patch.object(self.graph, "delete_subscription", side_effect=ApiError("unknown", uncertain=True)):
            with self.runtime(relay_factory=self.relay_factory()) as runtime:
                self.assertTrue(runtime._pending_callbacks())
                self.assertFalse(self.relay_instance.closed)
        with self.runtime(relay_factory=self.relay_factory()) as runtime:
            runtime.step()
            with runtime._db() as db:
                state = db.execute("SELECT state FROM subscriptions WHERE resource=?", (row["resource"],)).fetchone()[0]
            self.assertEqual(state, "retired")
            self.assertFalse(any(c[0] == "create" and c[1] == row["resource"] for c in self.graph.calls[3:]))

    def wait_until(self, predicate, seconds=2):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def test_slow_body_does_not_block_concurrent_validation_and_absolute_deadline_closes_it(self):
        with patch.object(webhooks, "REQUEST_DEADLINE_SECONDS", 1), self.runtime() as runtime:
            peer = socket.create_connection(runtime.server.server_address, timeout=2)
            self.addCleanup(peer.close)
            peer.sendall(b"POST /teams/notifications HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n{")
            stopped = threading.Event()

            def drip():
                try:
                    while not stopped.wait(0.05):
                        peer.sendall(b" ")
                except OSError:
                    pass

            thread = threading.Thread(target=drip, daemon=True)
            thread.start()
            try:
                self.assertTrue(self.wait_until(lambda: len(runtime.server.requests) == 1))
                started = time.monotonic()
                self.assertEqual(self.post(runtime, query="?validationToken=healthy"), (200, b"healthy"))
                self.assertLess(time.monotonic() - started, 0.8)
                # The peer remains active below its inactivity timeout, but the
                # absolute deadline still removes it and frees the slot.
                self.assertTrue(self.wait_until(lambda: not runtime.server.requests, seconds=1.8))
            finally:
                stopped.set()
                thread.join(timeout=1)

    def test_header_deadlines_and_fixed_worker_limit_release_capacity(self):
        with patch.object(webhooks, "MAX_ACTIVE_REQUESTS", 2), patch.object(webhooks, "REQUEST_DEADLINE_SECONDS", 0.7), self.runtime() as runtime:
            peers = []
            for _ in range(2):
                peer = socket.create_connection(runtime.server.server_address, timeout=2)
                peers.append(peer)
                self.addCleanup(peer.close)
                peer.sendall(b"POST /teams/notifications HTTP/1.1\r\nHost: ")
            self.assertTrue(self.wait_until(lambda: len(runtime.server.requests) == 2))
            extra = socket.create_connection(runtime.server.server_address, timeout=1)
            self.addCleanup(extra.close)
            try:
                extra.sendall(b"POST /teams/notifications?validationToken=over-limit HTTP/1.0\r\n\r\n")
                response = extra.recv(1024)
            except (ConnectionResetError, BrokenPipeError):
                response = b""
            self.assertEqual(response, b"")
            self.assertLessEqual(len(runtime.server.requests), 2)
            deadline = time.monotonic() + 1.2
            while runtime.server.requests and time.monotonic() < deadline:
                for peer in peers:
                    try:
                        peer.sendall(b"a")
                    except OSError:
                        pass
                time.sleep(0.05)
            self.assertTrue(runtime.server.quiet.wait(timeout=0.5))
            self.assertEqual(self.post(runtime, query="?validationToken=capacity-returned"), (200, b"capacity-returned"))

    def test_shutdown_closes_incomplete_requests_and_waits_for_bounded_handlers(self):
        with self.runtime() as runtime:
            server = runtime.server
            peer = socket.create_connection(server.server_address, timeout=2)
            self.addCleanup(peer.close)
            peer.sendall(b"POST /teams/notifications HTTP/1.1\r\nHost: ")
            self.assertTrue(self.wait_until(lambda: len(server.requests) == 1))
            started = time.monotonic()
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(server.quiet.is_set())
        self.assertEqual(len(server.requests), 0)

    def retired_row(self,runtime,name,*,state='retired',expires=None,retired_at=None,identity=True,attempted=None):
        resource='/chats/'+name+'/messages'
        with runtime._db() as db:
            db.execute('''INSERT INTO subscriptions(resource,id,secret,expires,state,attempted,retired_at)
                VALUES (?,?,?,?,?,?,?)''',(resource,'sub-'+name if identity else None,'synthetic-secret',
                self.now-7200 if expires is None else expires,state,self.now-10800 if attempted is None else attempted,
                self.now-7200 if retired_at is None else retired_at))
        return resource

    def test_expired_retired_metadata_frees_capacity_without_losing_uncertainty_or_inbox(self):
        runtime=self.runtime();runtime._setup()
        safe=self.retired_row(runtime,'safe')
        disconnected=self.retired_row(runtime,'disconnected',identity=False,attempted=0,expires=0)
        live=self.retired_row(runtime,'live',expires=self.now+60)
        pending=self.retired_row(runtime,'pending')
        inbox=self.retired_row(runtime,'inbox')
        recent=self.retired_row(runtime,'recent',retired_at=self.now)
        held=[self.retired_row(runtime,state,state=state) for state in ('creating','uncertain','renewing','rotating')]
        runtime._save_pending_callbacks({pending:{'url':CALLBACK,'state':'uncertain'}})
        resources=[safe,disconnected,live,pending,inbox,recent,*held]
        with runtime._db() as db:
            db.execute("INSERT INTO metadata VALUES('recovery_resources',?)",(json.dumps(resources),))
            # Callback rotation can change the row's current ID while an old
            # message remains queued. The destination still pins its source.
            db.execute('''INSERT INTO inbox(key,subscription,destination,message_id,lifecycle,created)
                VALUES ('queued','old-sub-inbox',?,'message','',?)''',
                (json.dumps({'kind':'chat','chat_id':'inbox'}),self.now))
        with patch.object(webhooks,'MAX_SUBSCRIPTIONS',len(resources)):
            self.assertEqual(runtime._register('/chats/new/messages')['state'],'new')
        with runtime._db() as db:
            remaining={row[0] for row in db.execute('SELECT resource FROM subscriptions')}
            recovery=json.loads(db.execute("SELECT value FROM metadata WHERE key='recovery_resources'").fetchone()[0])
        self.assertNotIn(safe,remaining);self.assertNotIn(disconnected,remaining)
        self.assertTrue({live,pending,inbox,recent,*held}.issubset(remaining))
        self.assertNotIn(safe,recovery);self.assertNotIn(disconnected,recovery)
        self.assertEqual(self.graph.calls,[])

    def test_retired_cleanup_is_batched_and_scheduled_under_repeated_source_churn(self):
        runtime=self.runtime();runtime._setup()
        for number in range(80):self.retired_row(runtime,'old-'+str(number))
        uncertain=self.retired_row(runtime,'unknown',state='uncertain',identity=False,expires=0)
        self.assertEqual(runtime._cleanup_retired(),webhooks.RETIRED_CLEANUP_BATCH)
        self.assertEqual(runtime._cleanup_retired(),0)
        self.now+=webhooks.RETENTION_MAINTENANCE_SECONDS
        self.assertEqual(runtime._cleanup_retired(),webhooks.RETIRED_CLEANUP_BATCH)
        with patch.object(webhooks,'MAX_SUBSCRIPTIONS',17):runtime._register('/chats/next-group/messages')
        with runtime._db() as db:
            remaining={row[0]:row[1] for row in db.execute('SELECT resource,state FROM subscriptions')}
        self.assertEqual(remaining,{uncertain:'uncertain','/chats/next-group/messages':'new'})
        self.assertEqual(self.graph.calls,[])

    def test_safe_retiree_precedes_legacy_grace_at_full_subscription_capacity(self):
        runtime=self.runtime();runtime._setup()
        legacy=[self.retired_row(runtime,'legacy-'+str(number),retired_at=0,
                                expires=self.now+60 if number==2 else None)
                for number in range(96)]
        safe=self.retired_row(runtime,'safe-expired')
        runtime._save_pending_callbacks({legacy[0]:{'url':CALLBACK,'state':'uncertain'}})
        with runtime._db() as db:
            db.execute('''INSERT INTO inbox(key,subscription,destination,message_id,lifecycle,created)
                VALUES ('held','old-subscription',?,'message','',?)''',
                (json.dumps({'kind':'chat','chat_id':'legacy-1'}),self.now))
        with patch.object(webhooks,'MAX_SUBSCRIPTIONS',97):
            self.assertEqual(runtime._cleanup_retired(),1)
            self.assertEqual(runtime._register('/chats/new-group/messages')['state'],'new')
        with runtime._db() as db:
            remaining={row['resource']:dict(row) for row in db.execute('SELECT * FROM subscriptions')}
        self.assertNotIn(safe,remaining)
        self.assertIn('/chats/new-group/messages',remaining)
        self.assertTrue(set(legacy).issubset(remaining))
        self.assertEqual(len(remaining),97)
        # The same bounded pass can seed grace only after making capacity;
        # held rotation, queued content and live expiry stay untouched.
        self.assertEqual(sum(remaining[row]['retired_at']==self.now for row in legacy),
                         webhooks.RETIRED_CLEANUP_BATCH-1)
        for row in legacy[:3]:self.assertEqual(remaining[row]['retired_at'],0)
        self.assertEqual(runtime._pending_callbacks()[legacy[0]]['state'],'uncertain')
        self.assertEqual(self.graph.calls,[])

    def test_retired_legacy_grace_and_pending_lifecycle_are_never_guessed_away(self):
        runtime=self.runtime();runtime._setup()
        legacy=self.retired_row(runtime,'legacy',retired_at=0)
        self.assertEqual(runtime._cleanup_retired(),0)
        with runtime._db() as db:
            self.assertEqual(db.execute('SELECT retired_at FROM subscriptions WHERE resource=?',(legacy,)).fetchone()[0],self.now)
            db.execute("INSERT INTO inbox(key,subscription,destination,message_id,lifecycle,created) VALUES ('lifecycle','previous-id','{}','','missed',?)",(self.now,))
        self.now+=webhooks.RETENTION_MAINTENANCE_SECONDS
        self.assertEqual(runtime._cleanup_retired(),0)
        with runtime._db() as db:
            self.assertIsNotNone(db.execute('SELECT 1 FROM subscriptions WHERE resource=?',(legacy,)).fetchone())
            db.execute('DELETE FROM inbox')
        self.now+=webhooks.RETENTION_MAINTENANCE_SECONDS
        self.assertEqual(runtime._cleanup_retired(),1)
        self.assertEqual(self.graph.calls,[])

    def test_discovery_does_not_retire_unknown_rotation_or_renewal_outcomes(self):
        runtime=self.runtime();runtime._setup()
        held={self.retired_row(runtime,state,state=state):state
              for state in ('creating','uncertain','renewing','rotating')}
        runtime._record_discovery([])
        self.now+=2*webhooks.RETENTION_MAINTENANCE_SECONDS
        self.assertEqual(runtime._cleanup_retired(),0)
        with runtime._db() as db:
            self.assertEqual({row[0]:row[1] for row in db.execute('SELECT resource,state FROM subscriptions')},held)
        self.assertEqual(self.graph.calls,[])


class OptionalChannelGraph(FakeGraph):
    def create_subscription(self, *args):
        result=super().create_subscription(*args)
        result['id']='channel-'+result['id']
        return result


class ResourceRouter:
    def __init__(self):
        self.base=FakeGraph();self.extra=OptionalChannelGraph();self.access='ready';self.revision='one'
    def __getattr__(self,name):return getattr(self.base,name)
    def channel_access_status(self):return {'state':self.access,'revision':self.revision}
    def for_resource(self,resource):
        if resource.startswith('/teams/'):
            if self.access!='ready':raise ApiError('Optional channel approval needed',status=401)
            return self.extra
        return self.base


class CatalogAssistant(FakeAssistant):
    behavior={'discover_channels':True}
    def __init__(self,graph):super().__init__();self.graph=graph
    def approved_channels(self):
        return [{'team_id':'team','channel_id':'channel','allowed_users':[USER]}] if self.graph.access=='ready' else []
    def channel_status(self):return {'state':self.graph.access}


class ChannelWebhookTests(unittest.TestCase):
    setUp=WebhookTests.setUp
    runtime=WebhookTests.runtime
    subscription=WebhookTests.subscription
    event=WebhookTests.event

    def test_meetings_are_subscribed_and_discovered_without_accepting_unknown_kinds(self):
        self.graph.chat_rows=[{'id':'meeting','chatType':'meeting'},{'id':'unknown','chatType':'unknownFutureValue'}]
        with self.runtime() as runtime:
            runtime.step()
            resources=[call[1] for call in self.graph.calls if call[0]=='create']
            self.assertIn('/chats/meeting/messages',resources)
            self.assertFalse(any('/unknown/' in resource for resource in resources))
            self.assertIn(('resync_chat','meeting'),self.assistant.calls)

    def test_existing_install_rediscover_meetings_once_without_optional_channel_enable(self):
        with self.runtime() as runtime:
            runtime.step()
            with runtime._db() as db:db.execute("DELETE FROM metadata WHERE key='chat_routing_version'")
        self.graph.chat_rows.append({'id':'meeting','chatType':'meeting'})
        with self.runtime() as runtime:
            runtime.step()
            self.assertTrue(any(call[0]=='create' and call[1]=='/chats/meeting/messages' for call in self.graph.calls))
            before=sum(call[0]=='chats' for call in self.graph.calls)
            runtime.step()
            self.assertEqual(sum(call[0]=='chats' for call in self.graph.calls),before)

    def test_saved_channel_approval_triggers_discovery_without_daily_wait(self):
        self.graph=ResourceRouter();self.graph.access='permission_required'
        self.assistant=CatalogAssistant(self.graph)
        with self.runtime() as runtime:
            runtime.step()
            self.assertEqual(self.graph.extra.calls,[])
            baseline=sum(call[0]=='resync_chat' for call in self.assistant.calls)
            self.graph.access='ready';self.graph.revision='two'
            runtime.step()
            self.assertTrue(any(call[0]=='create' for call in self.graph.extra.calls))
            self.assertIn(('resync_channel','team','channel'),self.assistant.calls)
            self.assertEqual(sum(call[0]=='resync_chat' for call in self.assistant.calls),baseline)
            before=len(self.assistant.calls)
            self.now+=301;runtime.step()
            self.assertEqual(len(self.assistant.calls),before)

    def test_optional_channel_401_does_not_stop_base_event_delivery(self):
        self.graph=ResourceRouter();self.assistant=CatalogAssistant(self.graph)
        resource='/teams/team/channels/channel/messages'
        self.graph.extra.create_errors[resource]=ApiError('Channel approval expired',status=401)
        with self.runtime() as runtime:
            runtime.step()
            self.assertFalse(runtime.authentication_required)
            row=self.subscription(runtime)
            runtime.enqueue(self.event(row))
            runtime.step()
            self.assertTrue(any(call[0]=='event' for call in self.assistant.calls))
            self.assertEqual(runtime.status()['state'],'running')
            self.assertEqual(runtime.status()['channel_access']['state'],'ready')

    def test_callback_rotation_parks_unavailable_channel_then_rotates_it_after_reapproval(self):
        self.graph=ResourceRouter();self.assistant=CatalogAssistant(self.graph)
        with self.runtime() as runtime:runtime.step()
        old_remote=list(self.graph.extra.remote)
        self.graph.access='permission_required';self.graph.revision='revoked'
        self.config['webhook']['public_url']='https://new.example/teams/notifications'
        with self.runtime() as runtime:
            runtime.step()
            self.assertEqual(runtime.status()['state'],'running')
            self.assertTrue(runtime._pending_callbacks())
            self.assertEqual(self.graph.extra.remote,old_remote)
            self.graph.access='ready';self.graph.revision='approved'
            runtime.step()
            self.assertEqual(runtime._pending_callbacks(),{})
            self.assertTrue(any(call[0]=='delete' for call in self.graph.extra.calls))
            self.assertTrue(all(remote['notificationUrl']=='https://new.example/teams/notifications'
                                for remote in self.graph.extra.remote))

    def test_unknown_channel_creation_stays_held_through_optional_reapproval(self):
        self.graph=ResourceRouter();self.assistant=CatalogAssistant(self.graph)
        self.graph.extra.create_error=ApiError('Uncertain original create',uncertain=True)
        with self.runtime() as runtime:runtime.step()
        self.graph.access='permission_required';self.graph.revision='revoked'
        self.config['webhook']['public_url']='https://new.example/teams/notifications'
        with self.runtime() as runtime:
            runtime.step()
            self.graph.access='ready';self.graph.revision='approved';runtime.step()
            self.assertTrue(runtime._pending_callbacks())
            self.assertEqual(sum(call[0]=='create' for call in self.graph.extra.calls),1)
            self.assertEqual(runtime.status()['state'],'running')

    def test_optional_channel_capacity_does_not_disable_available_chat_sources(self):
        self.graph=ResourceRouter();self.assistant=CatalogAssistant(self.graph)
        with self.runtime() as runtime,patch.object(webhooks,'MAX_SUBSCRIPTIONS',2):
            resources=runtime._desired()
            self.assertEqual(len(resources),2)
            self.assertFalse(any(resource.startswith('/teams/') for resource in resources))
            self.assertTrue(runtime._channel_coverage()['limit_reached'])


if __name__ == "__main__":
    unittest.main()
