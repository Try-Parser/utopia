"""Offline Graph boundaries, refresh serialization, and loopback PKCE fixtures."""
import base64
import hashlib
import json
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import urllib.parse
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import graph

CLIENT = "11111111-1111-4111-8111-111111111111"
TENANT = "22222222-2222-4222-8222-222222222222"
IDENTITY = "33333333-3333-4333-8333-333333333333"


class Adapter:
    def protect(self, data):
        return b"fixture-only:" + base64.b64encode(data)

    def unprotect(self, data):
        if not data.startswith(b"fixture-only:"):
            raise ValueError("invalid fixture")
        return base64.b64decode(data.removeprefix(b"fixture-only:"))


class FakeOAuth:
    def access_token(self):
        return "fixture-access-secret"

    def status(self):
        return {"identity_id": IDENTITY}


class QueueTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, tuple):
            return response
        return 200, {}, json.dumps(response).encode()


class GraphTests(unittest.TestCase):
    def test_default_transport_cancels_dribbling_headers_and_body_at_the_read_deadline(self):
        disconnected = threading.Event()
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append(self.path)
                if self.path == '/ready':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{}')
                    return
                try:
                    if self.path == '/headers':
                        self.wfile.write(b'HTTP/1.0 200 OK\r\nX-Wait: ')
                    else:
                        self.send_response(200)
                        self.end_headers()
                    # Progress more frequently than the socket timeout. A
                    # per-read idle timer could otherwise run for five seconds.
                    for _ in range(100):
                        self.wfile.write(b'x')
                        time.sleep(.05)
                    if self.path == '/headers':
                        self.wfile.write(b'\r\n\r\n')
                except OSError:
                    disconnected.set()

            do_POST = do_GET

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                for path in ('/headers', '/body'):
                    with self.subTest(path=path):
                        disconnected.clear()
                        start = time.monotonic()
                        write = path == '/headers'
                        with self.assertRaises(graph.RequestDeadline) as raised:
                            graph._json_call(graph.default_transport, 'POST' if write else 'GET', base + path,
                                             write=write, deadline=start + 2)
                        self.assertEqual(raised.exception.uncertain, write)
                        self.assertLess(time.monotonic() - start, 3.5)
                        self.assertTrue(disconnected.wait(1), 'Timed-out HTTP connection remained open')
                        self.assertEqual(graph._json_call(graph.default_transport, 'GET', base + '/ready',
                                                          deadline=time.monotonic() + 3), {})
                self.assertEqual(requests, ['/headers', '/ready', '/body', '/ready'])
            finally:
                server.shutdown()
                thread.join()

    def test_messages_follow_only_same_resource_pages_and_encode_id(self):
        path = graph.GRAPH + "/chats/19%3Aabc%40thread.v2/messages"
        transport = QueueTransport({"value": [{"id": "1"}], "@odata.nextLink": path + "?$skiptoken=next"},
                                   {"value": [{"id": "2"}]})
        api = graph.GraphClient(FakeOAuth(), transport)
        self.assertEqual([r["id"] for r in api.messages("19:abc@thread.v2")], ["1", "2"])  # ai-department-allow: email (synthetic Teams ID)
        self.assertEqual(len(transport.calls), 2)
        self.assertIn("19%3Aabc%40thread.v2", transport.calls[0][1])

    def test_real_teams_identifier_accepts_raw_nextlink_encoding(self):
        # Synthetic Teams identifiers; no real account or conversation data.
        for suffix in ("19:fixture@thread.v2", "19%3afixture%40thread.v2"):  # ai-department-allow: email (synthetic Teams ID)
            next_link = graph.GRAPH + "/chats/" + suffix + "/messages?$skiptoken=next"
            transport = QueueTransport({"value": [{"id": "first"}], "@odata.nextLink": next_link},
                                       {"value": [{"id": "second"}]})
            rows = graph.GraphClient(FakeOAuth(), transport).messages("19:fixture@thread.v2")  # ai-department-allow: email (synthetic Teams ID)
            self.assertEqual([row["id"] for row in rows], ["first", "second"])
            self.assertEqual(len(transport.calls), 2)

    def test_pagination_path_decoding_preserves_boundaries_and_rejects_traversal(self):
        paths = ["/chats/a%2Fmessages", "/chats/a/messages%2Fextra", "/chats/a/%2e%2e/messages",
                 "/chats/a/%2E/messages", "/chats/a/../messages", "/chats/a%5Cmessages/messages",
                 "/chats/a%00/messages", "/chats/a%zz/messages", "/chats/a%FF/messages",
                 "/chats/another/messages", "/chats/a/members"]
        for path in paths:
            with self.subTest(path=path):
                transport = QueueTransport({"value": [], "@odata.nextLink": graph.GRAPH + path})
                with self.assertRaises(graph.ApiError):
                    graph.GraphClient(FakeOAuth(), transport).messages("a")
                self.assertEqual(len(transport.calls), 1)
        # An encoded slash in an opaque ID is not equal to a literal path slash.
        transport = QueueTransport({"value": [], "@odata.nextLink": graph.GRAPH + "/chats/a/b/messages"})
        with self.assertRaises(graph.ApiError):
            graph.GraphClient(FakeOAuth(), transport).messages("a/b")
        self.assertEqual(len(transport.calls), 1)

    def test_watermark_is_parsed_and_encoded_with_matching_orderby(self):
        transport = QueueTransport({"value": []}, {"value": []})
        api = graph.GraphClient(FakeOAuth(), transport)
        api.messages("a", since="2026-10-29T01:02:03.123456Z")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0][1]).query)
        self.assertEqual(query["$orderby"], ["lastModifiedDateTime desc"])
        self.assertEqual(query["$filter"], ["lastModifiedDateTime gt 2026-10-29T01:02:03.123456Z"])
        api.messages("a")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[1][1]).query)
        self.assertEqual(query["$orderby"], ["lastModifiedDateTime desc"])
        self.assertNotIn("$filter", query)
        for since in ("2026-10-29T01:02:03Z or 1 eq 1", "2026-10-29", "2026-10-29T01:02:03+01:00", 1):
            with self.subTest(since=since):
                with self.assertRaisesRegex(graph.ApiError, "RFC3339 UTC"):
                    api.messages("a", since=since)
        self.assertEqual(len(transport.calls), 2)

    def test_foreign_credentials_and_changed_resource_links_never_called(self):
        urls = ["http://graph.microsoft.com/v1.0/chats/a/messages", "https://evil.example/v1.0/chats/a/messages",
                "https://graph.microsoft.com@evil.example/v1.0/chats/a/messages",  # ai-department-allow: email; synthetic URL credentials fixture
                "https://graph.microsoft.com:444/v1.0/chats/a/messages",
                "https://graph.microsoft.com/v1.0/users", "https://graph.microsoft.com/v1.0/chats/b/messages"]
        for url in urls:
            with self.subTest(url=url):
                transport = QueueTransport({"value": [], "@odata.nextLink": url})
                with self.assertRaises(graph.ApiError):
                    graph.GraphClient(FakeOAuth(), transport).messages("a")
                self.assertEqual(len(transport.calls), 1)

    def test_repeated_page_does_not_loop_or_return_partial_scan(self):
        url = graph.GRAPH + "/chats/a/messages?$skiptoken=one"
        transport = QueueTransport({"value": [{"id": "1"}], "@odata.nextLink": url},
                                   {"value": [], "@odata.nextLink": url})
        with self.assertRaisesRegex(graph.ApiError, "repeated"):
            graph.GraphClient(FakeOAuth(), transport).messages("a")
        self.assertEqual(len(transport.calls), 2)

    def test_page_limit_fails_explicitly(self):
        responses = [{"value": [], "@odata.nextLink": graph.GRAPH + "/chats/a/messages?$skiptoken=" + str(i)}
                     for i in range(50)]
        transport = QueueTransport(*responses)
        with self.assertRaisesRegex(graph.ApiError, "page limit"):
            graph.GraphClient(FakeOAuth(), transport).messages("a")
        self.assertEqual(len(transport.calls), 50)

    def test_send_escaped_html_same_chat_single_post(self):
        transport = QueueTransport({"id": "sent"})
        self.assertEqual(graph.GraphClient(FakeOAuth(), transport).send_chat("a/b", "<literal>"), {"id": "sent"})
        method, url, kwargs = transport.calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/chats/a%2Fb/messages"))
        self.assertEqual(json.loads(kwargs["body"])["body"], {"contentType": "html", "content": "&lt;literal&gt;"})

    def test_reply_with_quote_uses_exact_source_and_escaped_body_in_single_post(self):
        transport = QueueTransport({"id": "quoted-sent"})
        result = graph.GraphClient(FakeOAuth(), transport).send_chat_reply("a/b", "source/id", "<literal>")
        self.assertEqual(result, {"id": "quoted-sent"})
        self.assertEqual(len(transport.calls), 1)
        method, url, kwargs = transport.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, graph.GRAPH + "/chats/a%2Fb/messages/replyWithQuote")
        self.assertEqual(json.loads(kwargs["body"]), {
            "messageIds": ["source/id"],
            "replyMessage": {"body": {"contentType": "html", "content": "&lt;literal&gt;"}},
        })

    def test_quote_rejects_invalid_identity_and_text_before_any_request(self):
        for chat, source, text in (("chat", "", "reply"), ("chat", None, "reply"),
                                   ("chat", "..", "reply"), ("chat", "id\n", "reply"),
                                   ("", "source", "reply"), ("chat", "source", ""),
                                   ("chat", "source", "x" * 12001), ("chat", "source", None)):
            with self.subTest(chat=chat, source=source, size=len(text) if isinstance(text, str) else None):
                transport = QueueTransport()
                with self.assertRaises(graph.ApiError):
                    graph.GraphClient(FakeOAuth(), transport).send_chat_reply(chat, source, text)
                self.assertEqual(transport.calls, [])

    def test_failed_quote_never_falls_back_to_standalone_post(self):
        for response, uncertain in (((400, {}, b"rejected"), False),
                                    ((403, {}, b"denied"), False),
                                    ((503, {}, b"upstream"), True),
                                    (OSError("connection lost"), True)):
            with self.subTest(response=type(response).__name__, uncertain=uncertain):
                transport = QueueTransport(response)
                with self.assertRaises(graph.ApiError) as caught:
                    graph.GraphClient(FakeOAuth(), transport).send_chat_reply("chat", "source", "reply")
                self.assertEqual(caught.exception.uncertain, uncertain)
                self.assertEqual(len(transport.calls), 1)
                self.assertTrue(transport.calls[0][1].endswith("/messages/replyWithQuote"))

    def test_failures_redact_body_and_never_retry_uncertain_posts(self):
        for response, expected_uncertain in [(OSError("private access token leaked"), True),
                                             ((503, {}, b"private upstream text"), True),
                                             ((429, {"Retry-After": "12"}, b"private upstream text"), False),
                                             ((401, {}, b"private upstream text"), False),
                                             ((403, {}, b"private upstream text"), False),
                                             ((200, {}, b"invalid-json-private"), True)]:
            with self.subTest(response=type(response).__name__):
                transport = QueueTransport(response)
                with self.assertRaises(graph.ApiError) as caught:
                    graph.GraphClient(FakeOAuth(), transport).send_chat("a", "hello")
                self.assertEqual(caught.exception.uncertain, expected_uncertain)
                self.assertNotIn("private", str(caught.exception))
                self.assertEqual(len(transport.calls), 1)
                if caught.exception.status == 429:
                    self.assertEqual(caught.exception.retry_after, 12)

    def test_redirects_are_rejected_and_not_followed(self):
        transport = QueueTransport((302, {"Location": "https://evil.example"}, b""))
        with self.assertRaises(graph.ApiError) as caught:
            graph.GraphClient(FakeOAuth(), transport).messages("a")
        self.assertEqual(caught.exception.status, 302)
        self.assertIsNone(graph._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example"))

    def test_identity_and_channel_thread_binding(self):
        transport = QueueTransport({"id": "wrong"})
        with self.assertRaisesRegex(graph.ApiError, "identity"):
            graph.GraphClient(FakeOAuth(), transport).me()
        transport = QueueTransport({"id": IDENTITY}, {"id": "reply"})
        api = graph.GraphClient(FakeOAuth(), transport)
        self.assertEqual(api.me()["id"], IDENTITY)
        api.send_channel("team", "channel", "parent", "answer")
        self.assertTrue(transport.calls[-1][1].endswith("/teams/team/channels/channel/messages/parent/replies"))

    def test_channel_all_members_preserves_pagination(self):
        endpoint = graph.GRAPH + "/teams/team/channels/channel/allMembers"
        transport = QueueTransport({"value": [{"id": "direct"}], "@odata.nextLink": endpoint + "?$skiptoken=next"},
                                   {"value": [{"id": "indirect"}]})
        rows = graph.GraphClient(FakeOAuth(), transport).channel_members("team", "channel")
        self.assertEqual([item["id"] for item in rows], ["direct", "indirect"])
        self.assertEqual(transport.calls[0][1], endpoint)

    def test_chat_members_use_supported_api_without_odata_options(self):
        def transport(method,url,**kwargs):
            if urllib.parse.urlsplit(url).query:
                return 400,{},b'{"error":{"message":"Query options are not allowed"}}'
            return 200,{},b'{"value":[{"userId":"colleague"}]}'
        rows=graph.GraphClient(FakeOAuth(),transport).members('19:example@thread.v2')
        self.assertEqual(rows,[{'userId':'colleague'}])


class GraphEventTests(unittest.TestCase):
    def test_subscription_json_preserves_literal_teams_identifiers(self):
        package = self.package()
        raw = '/chats/19:fixture@thread.v2/messages'  # ai-department-allow: email (synthetic Teams ID)
        for resource in (raw, '/chats/19%3Afixture%40thread.v2/messages'):
            with self.subTest(resource=resource):
                transport = QueueTransport({'id': 'synthetic-sub'})
                api = package.GraphClient(FakeOAuth(), transport)
                api.create_subscription(resource, 'https://relay.example/notify', 'synthetic-state-' + 'x'*32,
                                        '2026-10-31T00:00:00Z', 'https://relay.example/notify')
                self.assertEqual(json.loads(transport.calls[0][2]['body'])['resource'], raw)
                self.assertEqual(transport.calls[0][0], 'POST')

    def package(self):
        # Subscription validation is shared with the package webhook module.
        sys.path.insert(0, str(ROOT / "scripts"))
        from teams_assistant import graph as package_graph
        return package_graph

    def test_targeted_messages_use_fixed_encoded_conversation_routes(self):
        transport = QueueTransport({"id": "chat"}, {"id": "message"}, {"id": "root"}, {"id": "reply"})
        api = graph.GraphClient(FakeOAuth(), transport)
        api.get_chat("chat/id")
        api.get_chat_message("chat/id", "message/id")
        api.get_channel_message("team", "channel", "root")
        api.get_channel_message("team", "channel", "root", "reply")
        self.assertEqual([call[1] for call in transport.calls], [
            graph.GRAPH + "/chats/chat%2Fid", graph.GRAPH + "/chats/chat%2Fid/messages/message%2Fid",
            graph.GRAPH + "/teams/team/channels/channel/messages/root",
            graph.GRAPH + "/teams/team/channels/channel/messages/root/replies/reply"])
        self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_subscription_create_renew_delete_use_basic_notifications_and_fixed_origin(self):
        package = self.package()
        transport = QueueTransport({"value": []}, {"id": "sub"}, {"id": "sub"}, (204, {}, b""))
        api = package.GraphClient(FakeOAuth(), transport)
        self.assertEqual(api.subscriptions(), [])
        api.create_subscription("/chats/chat/messages", "https://relay.example/notify", "synthetic-state-" + "x" * 32,
                                "2026-10-31T00:00:00Z", "https://relay.example/notify")
        api.renew_subscription("sub", "2026-10-31T00:00:00Z")
        api.delete_subscription("sub")
        self.assertEqual([call[0] for call in transport.calls], ["GET", "POST", "PATCH", "DELETE"])
        payload = json.loads(transport.calls[1][2]["body"])
        self.assertFalse(payload["includeResourceData"])
        self.assertEqual(payload["changeType"], "created,updated")
        self.assertEqual(payload["notificationUrl"], payload["lifecycleNotificationUrl"])
        self.assertEqual(set(json.loads(transport.calls[2][2]["body"])), {"expirationDateTime"})
        self.assertTrue(all(call[1].startswith(graph.GRAPH + "/subscriptions") for call in transport.calls))

    def test_subscription_rejects_arbitrary_resources_foreign_urls_and_callback_mismatch(self):
        package = self.package()
        transport = QueueTransport()
        api = package.GraphClient(FakeOAuth(), transport)
        for resource, callback, lifecycle in [
                ("/users/me/messages", "https://relay.example/notify", "https://relay.example/notify"),
                ("https://evil.example/chats/a/messages", "https://relay.example/notify", "https://relay.example/notify"),
                ("/chats/a/messages", "http://localhost/notify", "http://localhost/notify"),
                ("/chats/a/messages", "https://relay.example/notify", "https://other.example/notify")]:
            with self.subTest(resource=resource), self.assertRaises(package.ApiError):
                api.create_subscription(resource, callback, "synthetic-state-" + "x" * 32,
                                        "2026-10-31T00:00:00Z", lifecycle)
        self.assertEqual(transport.calls, [])

    def test_read_and_write_throttling_stops_all_following_calls_until_retry_after(self):
        for operation in ("read", "write"):
            with self.subTest(operation=operation):
                transport = QueueTransport((429, {"Retry-After": "120"}, b""), {"value": []})
                api = graph.GraphClient(FakeOAuth(), transport)
                with patch.object(graph.time, "monotonic", return_value=100):
                    with self.assertRaises(graph.ApiError):
                        api.chats() if operation == "read" else api.send_chat("chat", "hello")
                with patch.object(graph.time, "monotonic", return_value=219):
                    with self.assertRaises(graph.ApiError) as caught:
                        api.members("chat")
                self.assertEqual(caught.exception.retry_after, 1)
                self.assertEqual(len(transport.calls), 1)
                with patch.object(graph.time, "monotonic", return_value=220):
                    self.assertEqual(api.chats(), [])
                self.assertEqual(len(transport.calls), 2)

    def test_subscription_post_ambiguous_failure_is_not_retried(self):
        package = self.package()
        transport = QueueTransport(OSError("private upstream details"))
        api = package.GraphClient(FakeOAuth(), transport)
        with self.assertRaises(package.ApiError) as caught:
            api.create_subscription("/chats/chat/messages", "https://relay.example/notify", "synthetic-state-" + "x" * 32,
                                    "2026-10-31T00:00:00Z", "https://relay.example/notify")
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(len(transport.calls), 1)


class OAuthTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.vault = graph.TokenVault(Path(self.temporary.name) / "private.tokens", Adapter())
        self.config = {"client_id": CLIENT, "tenant_id": TENANT}

    def token(self, **extra):
        value = {"client_id": CLIENT, "tenant_id": TENANT, "identity_id": IDENTITY,
                 "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": time.time() + 300}
        value.update(extra)
        self.vault.save(value)

    def test_vault_roundtrip_corruption_and_no_plaintext_fallback(self):
        self.vault.save({"refresh_token": "sensitive-value"})
        self.assertNotIn(b"sensitive-value", self.vault.path.read_bytes())
        self.assertEqual(self.vault.load(), {"refresh_token": "sensitive-value"})
        self.vault.path.write_bytes(b"corrupt sensitive-value")
        with self.assertRaises(graph.ApiError) as caught:
            self.vault.load()
        self.assertNotIn("sensitive-value", str(caught.exception))
        if sys.platform != "win32":
            with self.assertRaises(graph.ApiError):
                graph.TokenVault(Path(self.temporary.name) / "dpapi-required").save({"secret": "never plaintext"})

    def test_refresh_is_serialized_rotates_refresh_and_status_has_no_tokens(self):
        self.token(expires_at=0)
        transport = QueueTransport({"access_token": "new-access", "refresh_token": "rotated-refresh", "expires_in": 3600})
        clients = [graph.OAuthClient(self.config, self.vault, transport) for _ in range(2)]
        answers = []
        threads = [threading.Thread(target=lambda c=c: answers.append(c.access_token())) for c in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(answers, ["new-access", "new-access"])
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(self.vault.load()["refresh_token"], "rotated-refresh")
        status = clients[0].status()
        self.assertNotIn("access_token", status)
        self.assertNotIn("refresh_token", status)
        for token in ("old-access", "old-refresh", "new-access", "rotated-refresh"):
            self.assertNotIn(token, json.dumps(status))

    def test_channel_member_scope_is_explicitly_supported(self):
        config = dict(self.config, graph_scopes=["ChannelMember.Read.All"])
        client = graph.OAuthClient(config, self.vault, QueueTransport())
        self.assertIn("ChannelMember.Read.All", client.scopes)
        with self.assertRaisesRegex(graph.ApiError, "Unsupported"):
            graph.OAuthClient(dict(self.config, graph_scopes=["Directory.ReadWrite.All"]), self.vault)

    def test_bound_channel_token_snapshot_rejects_concurrent_account_replacement_before_network(self):
        self.token()
        oauth_transport=QueueTransport()
        oauth=graph.OAuthClient(self.config,self.vault,oauth_transport)
        network=QueueTransport({'id':'not-sent'})
        client=graph.GraphClient(oauth,network)
        client.expected_identity=IDENTITY
        self.token(identity_id='44444444-4444-4444-8444-444444444444',expires_at=0)
        with self.assertRaises(graph.ApiError) as caught:client.send_channel('team','channel','root','hello')
        self.assertEqual(caught.exception.status,401)
        self.assertEqual(network.calls,[])
        self.assertEqual(oauth_transport.calls,[])

    def test_unattended_missing_and_cross_tenant_never_launch_browser(self):
        client = graph.OAuthClient(self.config, self.vault, QueueTransport())
        with patch.object(graph.webbrowser, "open", side_effect=AssertionError("no browser allowed")):
            with self.assertRaises(graph.ApiError):
                client.access_token()
            self.token(tenant_id="another tenant")
            with self.assertRaisesRegex(graph.ApiError, "different"):
                client.access_token()

    def test_local_callback_pkce_nonce_and_tenant_validation(self):
        observed = {}

        def browser(url):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            observed.update({k: v[0] for k, v in query.items()})
            def callback():
                callback_url = observed["redirect_uri"] + "?" + urllib.parse.urlencode({"state": observed["state"], "code": "fixture-code"})
                with urllib.request.urlopen(callback_url, timeout=3) as response:
                    self.assertEqual(response.status, 200)
            threading.Thread(target=callback, daemon=True).start()
            return True

        def transport(method, url, **kwargs):
            self.assertEqual(url, "https://login.microsoftonline.com/" + TENANT + "/oauth2/v2.0/token")
            posted = urllib.parse.parse_qs(kwargs["body"].decode())
            challenge = base64.urlsafe_b64encode(hashlib.sha256(posted["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
            self.assertEqual(challenge, observed["code_challenge"])
            claims = {"tid": TENANT, "aud": CLIENT, "oid": IDENTITY, "nonce": observed["nonce"],
                      "iss": "https://login.microsoftonline.com/" + TENANT + "/v2.0", "exp": time.time() + 300}
            payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
            return 200, {}, json.dumps({"access_token": "access", "refresh_token": "refresh", "expires_in": 3600,
                                       "id_token": "fixture." + payload + ".fixture"}).encode()

        with patch.object(graph.webbrowser, "open", side_effect=browser):
            result = graph.OAuthClient(self.config, self.vault, transport).login()
        self.assertTrue(result["signed_in"])
        self.assertEqual(result["identity_id"], IDENTITY)

    def test_wrong_oauth_state_never_redeems_code(self):
        transport = QueueTransport()
        def browser(url):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            def callback():
                try:
                    urllib.request.urlopen(query["redirect_uri"][0] + "?state=wrong&code=secret", timeout=3)
                except urllib.error.HTTPError:
                    pass
            threading.Thread(target=callback, daemon=True).start()
            return True
        with patch.object(graph.webbrowser, "open", side_effect=browser):
            with self.assertRaisesRegex(graph.ApiError, "state validation"):
                graph.OAuthClient(self.config, self.vault, transport).login()
        self.assertEqual(transport.calls, [])

    def test_wrong_tenant_and_nonce_id_tokens_not_saved(self):
        client = graph.OAuthClient(self.config, self.vault, QueueTransport())
        for tid, nonce in [(CLIENT, "expected"), (TENANT, "wrong")]:
            claims = {"tid": tid, "aud": CLIENT, "nonce": nonce, "oid": IDENTITY,
                      "iss": "https://login.microsoftonline.com/" + TENANT + "/v2.0", "exp": time.time() + 300}
            encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
            with self.assertRaisesRegex(graph.ApiError, "identity or tenant"):
                client._save_tokens({"access_token": "secret", "refresh_token": "secret", "expires_in": 3600,
                                     "id_token": "header." + encoded + ".signature"}, nonce="expected")
            self.assertEqual(self.vault.load(), {})


class DPAPITypeResourcesTests(unittest.TestCase):
    class FakeDPAPI:
        prefix=b'fixture-dpapi-only:'
        class Function:
            def __init__(self,callback):self.callback=callback
            def __call__(self,*args):return self.callback(*args)

        def __init__(self):
            self.read_bytes=graph.ctypes.string_at
            self.allocations={};self.source_types=set();self.target_types=set();self.free_calls=0;self.fail=False
            self.crypt=SimpleNamespace(
                CryptProtectData=self.Function(lambda *args:self.convert(args,False)),
                CryptUnprotectData=self.Function(lambda *args:self.convert(args,True)))
            self.kernel=SimpleNamespace(LocalFree=self.Function(self.free))

        def library(self,name,**kwargs):
            if name=='crypt32':return self.crypt
            if name=='kernel32':return self.kernel
            raise AssertionError('Unexpected native library')

        def convert(self,arguments,decrypt):
            source,target=arguments[0]._obj,arguments[-1]._obj
            self.source_types.add(type(source));self.target_types.add(type(target))
            if source is target:raise AssertionError('Each conversion must own distinct source/output blobs')
            if arguments[-2]!=1 or any(value is not None for value in arguments[2:5]):
                raise AssertionError('DPAPI flags or entropy changed')
            if decrypt:
                if arguments[1] is not None:raise AssertionError('Unprotect description must stay unset')
            elif arguments[1]!='Local Teams assistant':raise AssertionError('Protect description changed')
            payload=self.read_bytes(source.data,source.size)
            if self.fail or decrypt and not payload.startswith(self.prefix):return 0
            result=payload[len(self.prefix):] if decrypt else self.prefix+payload
            buffer=graph.ctypes.create_string_buffer(result)
            address=graph.ctypes.addressof(buffer);self.allocations[address]=buffer
            target.size=len(result)
            target.data=graph.ctypes.cast(buffer,graph.ctypes.POINTER(graph.ctypes.c_ubyte))
            return 1

        def free(self,pointer):
            address=graph.ctypes.cast(pointer,graph.ctypes.c_void_p).value
            del self.allocations[address];self.free_calls+=1
            return None

    def test_repeated_protect_unprotect_and_cached_status_reuse_one_blob_pointer_type(self):
        api=self.FakeDPAPI();adapter=graph._DPAPI()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'tokens.fixture'
            path.write_bytes(api.prefix+json.dumps({'client_id':CLIENT,'tenant_id':TENANT,
                'identity_id':IDENTITY,'refresh_token':'fixture-refresh-only','expires_at':time.time()+3600}).encode())
            client=graph.OAuthClient({'client_id':CLIENT,'tenant_id':TENANT},graph.TokenVault(path),QueueTransport())
            with patch.object(graph.os,'name','nt'), \
                 patch.object(graph.ctypes,'WinDLL',side_effect=api.library,create=True):
                encrypted=adapter.protect(b'warm fixture')
                self.assertEqual(adapter.unprotect(encrypted),b'warm fixture')
                self.assertTrue(client.status()['signed_in'])
                gc.collect();baseline=len(graph.ctypes._pointer_type_cache)
                for index in range(100):
                    payload=('synthetic fixture '+str(index)).encode()
                    encrypted=adapter.protect(payload)
                    self.assertEqual(adapter.unprotect(encrypted),payload)
                    self.assertTrue(client.status()['signed_in'])
                    self.assertEqual(api.allocations,{})
                gc.collect()
                self.assertEqual(len(graph.ctypes._pointer_type_cache),baseline)
        self.assertEqual(api.source_types,{graph.DataBlob})
        self.assertEqual(api.target_types,{graph.DataBlob})
        for operation in (api.crypt.CryptProtectData,api.crypt.CryptUnprotectData):
            self.assertIs(operation.argtypes[0],graph.DATA_BLOB_POINTER)
            self.assertIs(operation.argtypes[-1],graph.DATA_BLOB_POINTER)
        self.assertEqual(api.free_calls,303)

    def test_dpapi_failure_stays_redacted_and_copy_failure_frees_native_output(self):
        api=self.FakeDPAPI();adapter=graph._DPAPI()
        with patch.object(graph.os,'name','nt'), \
             patch.object(graph.ctypes,'WinDLL',side_effect=api.library,create=True):
            api.fail=True
            with self.assertRaisesRegex(graph.ApiError,'private token vault'):
                adapter.protect(b'synthetic fixture')
            self.assertEqual(api.free_calls,0);self.assertEqual(api.allocations,{})
            api.fail=False
            with patch.object(graph.ctypes,'string_at',side_effect=OSError('fixture copy failure')):
                with self.assertRaises(OSError):adapter.protect(b'synthetic fixture')
            self.assertEqual(api.free_calls,1);self.assertEqual(api.allocations,{})


if __name__ == "__main__":
    unittest.main()
