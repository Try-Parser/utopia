"""Synthetic scoped Datadog MCP investigations; no network, real auth or models."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import datadog


NOW = 1793275200
CURRENT = "https://mcp.datadoghq.com/v1/mcp"
LEGACY = "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp"


def schema():
    # Shape observed through an authorized initialize/tools/list discovery,
    # with no organization data, credentials or session values in the fixture.
    return {"type": "object", "required": ["query", "telemetry"], "additionalProperties": False, "properties": {"query": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"}, "limit": {"type": "number", "minimum": 1, "maximum": 1000}, "max_tokens": {"type": "number"}, "telemetry": {"type": "object", "required": ["intent"], "additionalProperties": False, "properties": {"intent": {"type": "string"}}}}}


class FakeMCP:
    def __init__(self, rows=None):
        self.calls = []
        self.schemas = {tool: schema() for tool in datadog.TOOLS}
        self.rows = rows if rows is not None else [{"timestamp": datadog._iso(NOW - 30), "service": "web-api", "env": "prod", "status": "error", "message": "Calendly booking failed: SLOT_UNAVAILABLE", "trace_id": "1234567890123456"}]
        self.result = None
        self.fail_tool = None

    def __call__(self, url, headers, message, max_bytes):
        self.calls.append((url, headers, message, max_bytes))
        method = message["method"]
        if method == "notifications/initialized":
            return {}, {}
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif method == "tools/list":
            result = {"tools": [{"name": tool, "inputSchema": data} for tool, data in self.schemas.items()] + [{"name": "delete_all_monitors", "inputSchema": {}}]}
        else:
            tool = message["params"]["name"]
            if tool == self.fail_tool:
                raise urllib.error.HTTPError(url, 429, "PRIVATE_ERROR_CANARY", {}, None)
            result = self.result or {"structuredContent": {"logs" if tool == datadog.TOOLS[0] else "spans": self.rows}}
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}, {"mcp-session-id": "synthetic-session-value"}


class DatadogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = self.root / "private-auth.json"
        self.write_store()
        self.config = {"mcp_url": CURRENT, "credential_file": str(self.store), "services": ["web-api"], "environments": ["prod"], "lookback_hours": 24}
        self.transport = FakeMCP()

    def write_store(self, expiry=NOW + 3600, resource=CURRENT, token="SYNTHETIC_ACCESS_TOKEN_VALUE"):
        self.store.write_text(json.dumps({"mcpOAuth": {"fixture": {"serverUrl": resource, "accessToken": token, "refreshToken": "SYNTHETIC_REFRESH_TOKEN_VALUE", "expiresAt": expiry * 1000, "discoveryState": {"irrelevant": "PRIVATE_METADATA_CANARY"}}}, "otherAccount": {"secret": "UNRELATED_CANARY"}}), encoding="utf-8")

    def client(self, config=None, transport=None):
        return datadog.Datadog(config or self.config, transport=transport or self.transport, clock=lambda: NOW)

    def test_unconfigured_investigation_has_explicit_availability_evidence_without_network(self):
        client = datadog.Datadog(transport=self.transport, clock=lambda: NOW)
        sources = client.search("Check Datadog for the booking error")
        self.assertEqual(client.status()["state"], "unconfigured")
        self.assertEqual(sources[0].id, "availability-datadog")
        self.assertIn("Datadog not queried", sources[0].text)
        self.assertEqual(self.transport.calls, [])

    def test_ordinary_project_question_never_reads_credentials_or_calls_datadog(self):
        client = self.client()
        with patch.object(datadog, "_read_file", side_effect=AssertionError("No account-store read")):
            self.assertEqual(client.search("What are the ENG-123 story points?"), [])
        self.assertEqual(client.status()["state"], "not_requested")
        self.assertEqual(self.transport.calls, [])

    def test_exact_resource_and_expiry_are_checked_without_refresh_or_store_mutation(self):
        for expiry, resource in ((NOW - 1, CURRENT), (NOW + 3600, LEGACY)):
            self.write_store(expiry=expiry, resource=resource)
            before = self.store.read_bytes()
            client = self.client()
            sources = client.search("Investigate Datadog booking errors")
            self.assertEqual(client.status()["state"], "auth_required")
            self.assertIn("reconnect", sources[0].text)
            self.assertEqual(self.transport.calls, [])
            self.assertEqual(self.store.read_bytes(), before)

    def test_connection_is_reread_after_owner_reconnects_without_copying_token(self):
        self.write_store(expiry=NOW - 1)
        client = self.client()
        client.search("Datadog errors")
        self.write_store(token="REPLACED_SYNTHETIC_TOKEN_VALUE")
        before = self.store.read_bytes()
        client.search("Datadog errors")
        self.assertEqual(client.status()["state"], "available")
        self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual(self.transport.calls[0][1]["Authorization"], "Bearer REPLACED_SYNTHETIC_TOKEN_VALUE")
        self.assertFalse(any(key in client.__dict__ for key in ("token", "refreshToken", "accessToken")))

    def test_generated_queries_keep_explicit_scope_time_and_fixed_telemetry(self):
        client = self.client()
        question = 'Datadog booking error ") OR service:* env:* customer@example.invalid'  # ai-department-allow: email — synthetic query-injection input.
        sources = client.search(question)
        calls = [message for _, _, message, _ in self.transport.calls if message["method"] == "tools/call"]
        self.assertEqual({call["params"]["name"] for call in calls}, set(datadog.TOOLS))
        for call in calls:
            args = call["params"]["arguments"]
            self.assertIn('(service:"web-api") AND (env:"prod")', args["query"])
            self.assertNotIn("service:*", args["query"])
            self.assertNotIn("example.invalid", args["query"])
            self.assertEqual(args["from"], datadog._iso(NOW - 86400))
            self.assertEqual(args["to"], datadog._iso(NOW))
            self.assertEqual(args["limit"], 4)
            self.assertEqual(args["max_tokens"], 8000)
            self.assertEqual(args["telemetry"]["intent"], "Read-only investigation of approved project errors.")
        self.assertEqual(client.status()["state"], "available")
        self.assertTrue(any(source.id.startswith("datadog-") for source in sources))
        self.assertTrue(all(source.url.startswith("https://app.datadoghq.com/") for source in sources if source.url))
        self.assertNotIn("SYNTHETIC_ACCESS_TOKEN_VALUE", repr(sources) + repr(client.status()))
        self.assertLessEqual(len(sources), 4)

    def test_unsupported_schema_never_calls_unscoped_tools(self):
        self.transport.schemas[datadog.TOOLS[0]]["required"].append("customer_credentials")
        self.transport.schemas[datadog.TOOLS[1]]["properties"].pop("from")
        client = self.client()
        sources = client.search("Check Datadog errors")
        self.assertEqual(client.status()["state"], "partial")
        self.assertIn("unsupported_tool_schema", client.status()["reason"])
        self.assertFalse(any(call[2]["method"] == "tools/call" for call in self.transport.calls))
        self.assertIn("none", sources[0].text)

    def test_partial_failure_keeps_successful_evidence_and_never_claims_trace_search(self):
        self.transport.fail_tool = datadog.TOOLS[1]
        client = self.client()
        sources = client.search("Datadog booking failed")
        self.assertEqual(client.status()["state"], "partial")
        self.assertEqual(client.status()["completed"], ["logs"])
        self.assertIn("Completed bounded searches: logs", sources[0].text)
        self.assertTrue(any(source.id.startswith("datadog-") for source in sources))
        self.assertNotIn("PRIVATE_ERROR_CANARY", repr(sources) + repr(client.status()))

    def test_scopes_and_time_limits_reject_raw_query_or_foreign_endpoint_configuration(self):
        for changes in ({"mcp_url": "https://mcp.datadoghq.com.evil.invalid/v1/mcp"}, {"mcp_url": CURRENT + "?token=secret"}, {"services": ["web-api OR service:*"]}, {"environments": ["*"]}, {"lookback_hours": 169}, {"lookback_hours": True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.client({**self.config, **changes})
        self.assertEqual(self.transport.calls, [])

    def test_payload_and_metadata_attributes_never_enter_sources(self):
        self.transport.rows[0].update({"message": 'request_body={"password":"PRIVATE_PASSWORD_CANARY","session":"PRIVATE_SESSION_CANARY"}', "cookie": "PRIVATE_COOKIE_CANARY", "attributes": {"token": "PRIVATE_TOKEN_CANARY", "user": "PRIVATE_USER_CANARY"}})
        sources = self.client().search("Datadog failed")
        combined = repr(sources)
        for value in ("PRIVATE_PASSWORD_CANARY", "PRIVATE_SESSION_CANARY", "PRIVATE_COOKIE_CANARY", "PRIVATE_TOKEN_CANARY", "PRIVATE_USER_CANARY"):
            self.assertNotIn(value, combined)
        self.assertIn("message omitted", combined)

    def test_message_email_phone_and_address_are_redacted(self):
        self.transport.rows[0]["message"] = "Booking failed contact@example.invalid +1 (415) 555-0100 192.0.2.44"  # ai-department-allow: email — synthetic log PII.
        sources = self.client().search("Datadog booking failed")
        combined = repr(sources)
        for value in ("contact@example.invalid", "415", "192.0.2.44"):  # ai-department-allow: email — synthetic PII must not escape.
            self.assertNotIn(value, combined)

    def test_foreign_service_environment_and_outside_window_records_are_dropped(self):
        base = self.transport.rows[0]
        self.transport.rows = [{**base, "service": "other-private-service", "message": "PRIVATE_FOREIGN_CANARY"}, {**base, "env": "other-env", "message": "PRIVATE_ENV_CANARY"}, {**base, "timestamp": datadog._iso(NOW - 8 * 86400), "message": "PRIVATE_OLD_CANARY"}]
        client = self.client()
        sources = client.search("Datadog failed")
        self.assertEqual(len(sources), 1)
        self.assertEqual(client.status()["sources"], 0)
        self.assertNotIn("PRIVATE_", repr(sources))
        self.assertIn("do not establish incident absence", sources[0].text)

    def test_tsv_metadata_links_and_extra_columns_are_not_treated_as_tools_or_sources(self):
        timestamp = datadog._iso(NOW - 10)
        self.transport.result = {"content": [{"type": "text", "text": '<METADATA><next>https://evil.invalid/private</next></METADATA>\n<TSV_DATA>\ntimestamp\tmessage\tservice\tenv\tstatus\tcookie\n' + timestamp + '\tBooking failed\tweb-api\tprod\terror\tPRIVATE_COOKIE_CANARY\n</TSV_DATA>'}]}
        sources = self.client().search("Datadog failed")
        self.assertTrue(any(source.id.startswith("datadog-") for source in sources))
        self.assertNotIn("evil.invalid", repr(sources))
        self.assertNotIn("PRIVATE_COOKIE_CANARY", repr(sources))
        self.assertTrue(all(call[0] == CURRENT for call in self.transport.calls))

    def test_actual_yaml_wrapper_extracts_only_known_fields_without_loading_yaml_objects(self):
        timestamp = datadog._iso(NOW - 10)
        self.transport.result = {"content": [{"type": "text", "text": '<METADATA><count>1</count><logs_explorer_url>https://evil.invalid/private</logs_explorer_url></METADATA>\n<YAML_DATA>\n- timestamp: \'' + timestamp + "'\n  message: 'Calendly booking failed: SLOT_UNAVAILABLE'\n  service: web-api\n  env: prod\n  version: OTHER_PRIVATE_VERSION_CANARY\n  status: error\n  host: PRIVATE_HOST_CANARY\n  span_id: 'PRIVATE_SPAN_CANARY'\n  trace_id: 1234567890123456\n  attributes:\n    custom.service: PRIVATE_ATTRIBUTE_CANARY\n    request_body: PRIVATE_BODY_CANARY\n    unsafe: !!python/object/apply:os.system ['PRIVATE_COMMAND_CANARY']\n</YAML_DATA>"}]}
        client = self.client()
        sources = client.search("Datadog booking failed")
        self.assertEqual(client.status()["state"], "available")
        self.assertTrue(any(source.id.startswith("datadog-") for source in sources))
        combined = repr(sources)
        self.assertIn("SLOT_UNAVAILABLE", combined)
        self.assertIn("1234567890123456", combined)
        self.assertNotIn("PRIVATE_", combined)
        self.assertNotIn("evil.invalid", combined)

    def test_yaml_block_message_is_bounded_and_sensitive_multiline_content_is_omitted(self):
        timestamp = datadog._iso(NOW - 10)
        self.transport.result = {"content": [{"type": "text", "text": "<YAML_DATA>\n- timestamp: '" + timestamp + "'\n  service: web-api\n  env: prod\n  status: error\n  message: |-\n    Booking failed\n    session: PRIVATE_MULTILINE_CANARY\n  attributes:\n    error:\n      id: error-12345\n</YAML_DATA>"}]}
        sources = self.client().search("Datadog error")
        self.assertIn("message omitted", repr(sources))
        self.assertNotIn("PRIVATE_MULTILINE_CANARY", repr(sources))
        self.assertIn("error-12345", repr(sources))

    def test_yaml_wrapper_json_flow_span_attributes_are_sanitized_operational_evidence(self):
        rows = [{"attributes": {"start_timestamp": datadog._iso(NOW - 10), "service": "web-api", "status": "error", "custom": {"env": "prod", "error": {"message": "Booking failed", "id": "error-12345"}, "request_body": "PRIVATE_REQUEST_CANARY"}, "trace_id": "1234567890123456"}, "host": "PRIVATE_HOST_CANARY"}]
        self.transport.result = {"content": [{"type": "text", "text": "<METADATA><count>129</count><displayed_items>1</displayed_items></METADATA><YAML_DATA>" + json.dumps(rows) + "</YAML_DATA>"}]}
        sources = self.client().search("Datadog error")
        self.assertTrue(any(source.id.startswith("datadog-") for source in sources))
        self.assertIn("Booking failed", repr(sources))
        self.assertNotIn("PRIVATE_", repr(sources))

    def test_actual_hosted_flow_syntax_and_lowercase_timestamp_trace_fields_convert_to_sources(self):
        text = "[{id: span-fixture, starttimestamp: '" + datadog._iso(NOW - 10) + "', endtimestamp: '" + datadog._iso(NOW - 9) + "', type: web, service: web-api, env: prod, status: error, traceid: 1234567890123456, host: 'PRIVATE_HOST_CANARY', tags: [], custom: {env: prod, error.message: Booking failed, error.stack: \"PRIVATE_STACK_CANARY\\nPRIVATE_SECOND_LINE\", http: {headers: {cookie: 'PRIVATE_COOKIE_CANARY'}}, escaped: 'It''s data', unicode: \"\\u0041\"}}]"
        self.transport.result = {"content": [{"type": "text", "text": "<METADATA><count>129</count><displayed_items>1</displayed_items></METADATA><YAML_DATA>" + text + "</YAML_DATA>"}]}
        client = self.client()
        sources = client.search("Datadog error")
        self.assertEqual(client.status()["state"], "available")
        self.assertTrue(any(source.id.startswith("datadog-") for source in sources))
        self.assertIn("Booking failed", repr(sources))
        self.assertIn("1234567890123456", repr(sources))
        self.assertNotIn("PRIVATE_", repr(sources))

    def test_flow_parser_rejects_aliases_tags_duplicate_keys_and_malformed_structures(self):
        for text in ("[{service: *private}]", "[{service: !unsafe value}]", "[{service: &anchor value}]", "[{service: one, service: two}]", "[{service: one}", "[{", "[{service: one}] trailing", "[{service: ?complex}]"):
            with self.subTest(text=text), self.assertRaises(datadog._Failure):
                datadog._Flow(text).decode()

    def test_flow_parser_enforces_input_depth_node_collection_and_scalar_limits(self):
        values = ("[" * 18 + "plain" + "]" * 18, "[" + ",".join("value" for _ in range(129)) + "]", "[" + ",".join("[" + ",".join("value" for _ in range(120)) + "]" for _ in range(60)) + "]", '["' + "a" * 65538 + '"]', "[" + "a" * (datadog.MAX_RESPONSE + 1) + "]")
        for text in values:
            with self.subTest(length=len(text)), self.assertRaises(datadog._Failure):
                datadog._Flow(text).decode()

    def test_explicit_decimal_and_hex_trace_ids_round_trip_into_exact_scoped_filters(self):
        identifiers = ("1234567890123456", "18446744073709551615", "0123456789abcdef", "0123456789abcdef0123456789abcdef")
        client = self.client()
        for identifier in identifiers:
            with self.subTest(identifier=identifier):
                row = {**self.transport.rows[0], "trace_id": identifier}
                source = client._source(row, datadog.TOOLS[0], "trusted scope", NOW - 86400, NOW)
                self.assertIn("Trace ID: " + identifier, source.text)
                followup = "Investigate " + next(line for line in source.text.splitlines() if line.startswith("Trace ID: "))
                for spans in (False, True):
                    query = client._query(followup, (), spans=spans)
                    self.assertIn('(service:"web-api") AND (env:"prod")', query)
                    self.assertIn('trace_id:"' + identifier + '"', query)
                    self.assertIn('@trace_id:"' + identifier + '"', query)
                    self.assertNotIn("status:error", query)

    def test_trace_query_filters_do_not_accept_syntax_injection_or_non_contextual_numbers(self):
        client = self.client()
        query = client._query('Investigate trace_id=1234567890123456 OR service:* env:*', (), spans=True)
        self.assertIn('trace_id:"1234567890123456"', query)
        self.assertNotIn("service:*", query)
        self.assertNotIn("env:*", query)
        for question in ("Investigate invoice 1234567890123456", "Investigate trace 1234567890123456injected", "Investigate trace " + "a" * 33):
            with self.subTest(question=question):
                self.assertNotIn('trace_id:"', client._query(question, (), spans=True))

    def test_yaml_empty_data_and_permission_error_are_distinct(self):
        self.transport.result = {"content": [{"type": "text", "text": "<YAML_DATA>\n[]\n</YAML_DATA>"}]}
        client = self.client()
        sources = client.search("Datadog errors")
        self.assertEqual(client.status()["state"], "available")
        self.assertIn("0 sanitized", sources[0].text)
        self.transport.result = {"isError": True, "content": [{"type": "text", "text": "Permission denied PRIVATE_PERMISSION_CANARY"}]}
        sources = client.search("Datadog errors")
        self.assertEqual(client.status()["state"], "auth_required")
        self.assertNotIn("PRIVATE_PERMISSION_CANARY", repr(sources))

    def test_non_error_natural_language_permission_failure_is_not_zero_matches(self):
        self.transport.result = {"content": [{"type": "text", "text": "Access denied: PRIVATE_PERMISSION_CANARY"}]}
        client = self.client()
        sources = client.search("Datadog errors")
        self.assertEqual(client.status()["state"], "auth_required")
        self.assertIn("Do not claim logs", sources[0].text)

    def test_explicit_zero_metadata_without_data_wrapper_is_successful_empty_search(self):
        self.transport.result = {"content": [{"type": "text", "text": "<METADATA><count>0</count><displayed_items>0</displayed_items></METADATA>"}]}
        client = self.client()
        sources = client.search("Datadog errors")
        self.assertEqual(client.status()["state"], "available")
        self.assertIn("0 sanitized", sources[0].text)

    def test_matched_rows_hidden_by_server_budget_are_partial_not_zero_results(self):
        self.transport.result = {"content": [{"type": "text", "text": "<METADATA><count>129</count><displayed_items>0</displayed_items><insufficient_tokens>true</insufficient_tokens><is_truncated>true</is_truncated></METADATA><YAML_DATA>[]</YAML_DATA>"}]}
        client = self.client()
        sources = client.search("Datadog error")
        self.assertEqual(client.status()["state"], "partial")
        self.assertEqual(client.status()["reason"], "response_budget_or_truncation_exhausted")
        self.assertIn("investigation is incomplete", sources[0].text)

    def test_auth_failure_and_oversized_response_are_visible_without_raw_exception(self):
        def unauthorized(url, headers, message, max_bytes):
            raise urllib.error.HTTPError(url, 401, "PRIVATE_SERVER_CANARY", {}, None)
        client = self.client(transport=unauthorized)
        sources = client.search("Datadog error")
        self.assertEqual(client.status()["state"], "auth_required")
        self.assertNotIn("PRIVATE_SERVER_CANARY", repr(sources))
        def oversized(url, headers, message, max_bytes):
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"padding": "x" * max_bytes}}, {}
        client = self.client(transport=oversized)
        self.assertEqual(client.search("Datadog error")[0].id, "availability-datadog")
        self.assertEqual(client.status()["state"], "partial")

    def test_redirects_are_refused_and_private_store_cannot_be_a_repository_file(self):
        with self.assertRaises(datadog._Failure):
            datadog._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.invalid")
        client = datadog.Datadog(self.config, transport=self.transport, clock=lambda: NOW, private_roots=[self.root])
        client.search("Datadog error")
        self.assertEqual(client.status()["state"], "unconfigured")
        self.assertEqual(self.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
