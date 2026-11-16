"""Read-only, scoped Datadog evidence through an existing private MCP login.

No model can select tools, queries, credentials or destinations. The existing
OAuth store remains owned by its original client: this module never refreshes,
copies or writes it. Transport injection is ``(url, headers, message, max_bytes)
-> (JSON-RPC response dict, response headers dict)`` for one bounded HTTP POST.
"""

import csv
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .knowledge import Source, _clean, _read_file
from .privacy import contains_sensitive_material


MCP_URLS = {"https://mcp.datadoghq.com/v1/mcp", "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp"}
APP_URL = "https://app.datadoghq.com"
TOOLS = ("search_datadog_logs", "search_datadog_spans")
MAX_RESPONSE = 512 * 1024
MAX_STORE = 2 * 1024 * 1024
MAX_ROWS = 12
TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
TRACE_VALUE = r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{16}|[0-9]{1,32})"
TRACE_CONTEXT = re.compile(r"\btrace(?:[_ -]?id)?(?:\s*[:=#]\s*|\s+)[`'\"]?(" + TRACE_VALUE + r")(?![A-Za-z0-9_-])", re.I)
ERROR_INTENT = re.compile(r"\b(?:datadog|logs?|traces?|tracing|stacktrace|errors?|fail(?:ed|ure|ures|ing)?|timeouts?|incidents?|debug(?:ging)?|investigat\w*|root\s+cause)\b", re.I)
TICKET = re.compile(r"\b[A-Z][A-Z0-9_]{0,20}-[1-9][0-9]{0,10}\b", re.I)
CHECK_INTENT = re.compile(r"\b(?:check|why|diagnos\w*|investigat\w*|debug\w*)\b", re.I)
SIGNALS = ("booking", "calendly", "checkout", "invoice", "subscription", "timeout", "webhook", "payment", "validation", "exception", "connection")
PAYLOAD = re.compile(r"\b(?:cookie|authorization|password|passwd|secret|token|payload|session|request[_ .-]?body|response[_ .-]?body|first[_ .-]?name|last[_ .-]?name|user[_ .-]?name|customer|attorney|client[_ .-]?name|address|phone|email)\b|(?:\b(?:user|client|name)\s*[:=])", re.I)


class _Failure(Exception):
    def __init__(self, reason, state="partial"):
        super().__init__(reason)
        self.reason, self.state = reason, state


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise _Failure("redirect_refused")


def _post(url, headers, message, max_bytes):
    if url not in MCP_URLS:
        raise _Failure("untrusted_endpoint")
    request = urllib.request.Request(url, data=json.dumps(message).encode(), headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=12) as response:
        response_headers = {key.lower(): value for key, value in response.headers.items()}
        if response.status == 202 and "id" not in message:
            return {}, response_headers
        if response.status != 200:
            raise _Failure("request_failed")
        if int(response.headers.get("Content-Length", "0")) > max_bytes:
            raise _Failure("response_too_large")
        if response.headers.get_content_type() == "text/event-stream":
            # Stop at this response rather than waiting for a long-lived SSE
            # connection to close. Ignore progress; never service server calls.
            total, chunks, events = 0, [], 0
            while total <= max_bytes and events < 32:
                line = response.readline(min(65536, max_bytes - total + 1))
                if not line:
                    break
                total += len(line)
                if total > max_bytes:
                    raise _Failure("response_too_large")
                if line.rstrip(b"\r\n") == b"":
                    events += 1
                    if chunks:
                        item = json.loads(b"\n".join(chunks))
                        if isinstance(item, dict) and item.get("id") == message.get("id") and ("result" in item or "error" in item):
                            return item, response_headers
                        chunks = []
                elif line.startswith(b"data:"):
                    chunks.append(line[5:].strip())
            raise _Failure("unsupported_stream_response")
        if response.headers.get_content_type() != "application/json":
            raise _Failure("unsupported_response_type")
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise _Failure("response_too_large")
        return json.loads(data), response_headers


def investigation_requested(question, jira_sources=()):
    if ERROR_INTENT.search(question[:12000]):
        return True
    evidence = " ".join((source.title + " " + source.text)[:4000] for source in jira_sources[:3])
    return bool(TICKET.search(question) and CHECK_INTENT.search(question) and ERROR_INTENT.search(evidence))


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _epoch(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value / 1000 if value > 10**12 else value)
    if isinstance(value, str) and len(value) < 64:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    raise ValueError("Timestamp with timezone required")


def _message(value):
    text = str(value or "")[:4000]
    if PAYLOAD.search(text) or text.lstrip().startswith(("{", "[")):
        return "[message omitted: potentially sensitive payload]"
    text = _clean(text, 900)
    text = re.sub(r"https?://\S+|[A-Za-z]:[\\/]Users[\\/]\S+|/home/\S+", "[private location]", text)
    text = re.sub(r"(?<!\w)(?:\+?\d[\d ()-]{7,}\d)(?!\w)|\b(?:\d{1,3}\.){3}\d{1,3}\b", "[number or address]", text)
    text = re.sub(r"\b[A-Za-z0-9_-]{32,}\b", "[opaque value]", text)
    return text


def _at(record, *paths):
    for path in paths:
        value = record
        for key in path.split("/"):
            value = value.get(key) if isinstance(value, dict) else None
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return value
    return ""


class _Flow:
    """Bounded YAML-flow data subset, without constructors, aliases or tags."""
    def __init__(self, text):
        if len(text) > MAX_RESPONSE:
            raise _Failure("response_too_large")
        self.text, self.index, self.nodes = text, 0, 0

    def _space(self):
        while self.index < len(self.text) and self.text[self.index].isspace():
            self.index += 1

    def _quoted(self):
        quote = self.text[self.index]
        self.index += 1
        value = []
        escapes = {'0': '\0', 'a': '\a', 'b': '\b', 't': '\t', 'n': '\n', 'v': '\v', 'f': '\f', 'r': '\r', 'e': '\x1b', ' ': ' ', '"': '"', '/': '/', '\\': '\\', 'N': '\x85', '_': '\xa0', 'L': '\u2028', 'P': '\u2029'}
        while self.index < len(self.text) and len(value) <= 65536:
            character = self.text[self.index]
            self.index += 1
            if character == quote:
                if quote == "'" and self.index < len(self.text) and self.text[self.index] == "'":
                    value.append("'")
                    self.index += 1
                    continue
                return "".join(value)
            if character == "\\" and quote == '"':
                if self.index >= len(self.text):
                    break
                escape = self.text[self.index]
                self.index += 1
                if escape in escapes:
                    value.append(escapes[escape])
                elif escape in ("x", "u", "U"):
                    count = {"x": 2, "u": 4, "U": 8}[escape]
                    digits = self.text[self.index:self.index + count]
                    if len(digits) != count or not re.fullmatch(r"[a-fA-F0-9]+", digits):
                        raise _Failure("unsupported_flow_scalar")
                    value.append(chr(int(digits, 16)))
                    self.index += count
                elif escape in ("\r", "\n"):
                    self._space()
                else:
                    raise _Failure("unsupported_flow_scalar")
            elif character in ("\r", "\n"):
                value.append(" ")
                self._space()
            else:
                value.append(character)
        raise _Failure("unsupported_flow_scalar")

    def _plain(self, key=False):
        start = self.index
        while self.index < len(self.text):
            character = self.text[self.index]
            if character in "[]{}," or (key and character == ":"):
                break
            if character == ":" and self.index + 1 < len(self.text) and self.text[self.index + 1].isspace():
                raise _Failure("unsupported_flow_scalar")
            self.index += 1
            if self.index - start > 65536:
                raise _Failure("flow_scalar_limit")
        value = self.text[start:self.index].strip()
        if not value or value[0] in "!&*?#|>" or " #" in value:
            raise _Failure("unsupported_flow_scalar")
        if key:
            if not re.fullmatch(r"[A-Za-z_@][A-Za-z0-9_@./-]{0,127}", value):
                raise _Failure("unsupported_flow_key")
            return value
        if value in ("null", "Null", "NULL", "~"):
            return None
        if value in ("true", "True", "TRUE", "false", "False", "FALSE"):
            return value.lower() == "true"
        # Keep numbers as strings: operational IDs must not lose precision,
        # and arbitrary scalar data must not trigger numeric coercion work.
        return value

    def _value(self, depth=0):
        self._space()
        self.nodes += 1
        if depth > 16 or self.nodes > 6000 or self.index >= len(self.text):
            raise _Failure("flow_structure_limit")
        character = self.text[self.index]
        if character in ("'", '"'):
            return self._quoted()
        if character not in ("[", "{"):
            return self._plain()
        self.index += 1
        mapping = character == "{"
        end = "}" if mapping else "]"
        value = {} if mapping else []
        self._space()
        if self.index < len(self.text) and self.text[self.index] == end:
            self.index += 1
            return value
        while self.index < len(self.text):
            if len(value) >= (512 if mapping else 128):
                raise _Failure("flow_structure_limit")
            self._space()
            if self.index >= len(self.text):
                break
            if mapping:
                key = self._quoted() if self.text[self.index] in ("'", '"') else self._plain(key=True)
                self._space()
                if key in value or len(key) > 128 or self.index >= len(self.text) or self.text[self.index] != ":":
                    raise _Failure("unsupported_flow_key")
                self.index += 1
                value[key] = self._value(depth + 1)
            else:
                value.append(self._value(depth + 1))
            self._space()
            if self.index >= len(self.text):
                break
            if self.text[self.index] == end:
                self.index += 1
                return value
            if self.text[self.index] != ",":
                raise _Failure("unsupported_flow_separator")
            self.index += 1
            self._space()
            if self.index < len(self.text) and self.text[self.index] == end:
                self.index += 1
                return value
        raise _Failure("unsupported_flow_structure")

    def decode(self):
        value = self._value()
        self._space()
        if self.index != len(self.text):
            raise _Failure("unsupported_flow_suffix")
        return value


def _yaml_records(text):
    """Read the server's simple record lists without a general YAML evaluator.

    Unknown fields, tags, aliases and containers are discarded. Only the
    documented operational columns and their known attribute paths are read.
    Quoted/block strings are bounded data, never objects or instructions.
    """
    if text.strip() in ("", "[]", "logs: []", "spans: []"):
        return []
    # The hosted span tool also places JSON flow arrays in this YAML wrapper.
    # JSON is a restricted YAML subset and needs no YAML object construction.
    if text.lstrip().startswith("["):
        try:
            flow = json.loads(text)
        except ValueError:
            flow = _Flow(text).decode()
        if isinstance(flow, list):
            return flow[:MAX_ROWS]
    allowed = {"timestamp", "start_timestamp", "service", "env", "status", "message", "trace_id", "error.id", "error_id", "error.message", "id"}
    rows, current, stack = [], None, []
    sequence_indent, block_indent, block_key, block_lines = None, None, None, []

    def finish_block():
        nonlocal block_indent, block_key, block_lines
        if current is not None and block_key is not None:
            current[block_key] = "\n".join(block_lines)[:4000]
        block_indent, block_key, block_lines = None, None, []

    for line in text.splitlines()[:2000]:
        if block_indent is not None and (not line.strip() or len(line) - len(line.lstrip()) > block_indent):
            if sum(map(len, block_lines)) < 4000:
                block_lines.append(line.strip())
            continue
        finish_block()
        match = re.fullmatch(r"( *)(- +)?([A-Za-z_][A-Za-z0-9_.-]{0,63}): *(.*)", line)
        if not match:
            continue
        leading, sequence, key, raw = match.groups()
        indentation = len(leading) + (len(sequence) if sequence else 0)
        if sequence and (sequence_indent is None or len(leading) == sequence_indent):
            sequence_indent = len(leading)
            if current is not None:
                rows.append(current)
            if len(rows) >= MAX_ROWS:
                break
            current, stack = {}, []
        if current is None:
            continue
        stack = [(level, name) for level, name in stack if level < indentation]
        parents = tuple(name for _, name in stack)
        if not raw:
            stack.append((indentation, key))
            continue
        if parents not in ((), ("attributes",), ("attributes", "attributes"), ("error",), ("attributes", "error"), ("attributes", "attributes", "error")):
            continue
        canonical = "error." + key if parents and parents[-1] == "error" and key in ("id", "message") else key
        if canonical not in allowed or raw.startswith(("!", "&", "*", "{", "[")):
            continue
        if raw in ("|", "|-", ">", ">-"):
            if canonical == "message":
                block_indent, block_key = indentation, canonical
            continue
        if raw.startswith('"'):
            try:
                value = json.loads(raw)
            except ValueError:
                value = "[message omitted: unsupported quoted scalar]" if canonical == "message" else ""
        elif raw.startswith("'"):
            value = raw[1:-1].replace("''", "'") if raw.endswith("'") else ""
        else:
            value = raw
        if isinstance(value, str):
            # Canonical fields are flat; this cannot materialize arbitrary
            # source structures or preserve unknown sensitive attributes.
            current.setdefault(canonical, value[:4000])
    finish_block()
    if current is not None and len(rows) < MAX_ROWS:
        rows.append(current)
    if not rows:
        raise _Failure("unsupported_record_shape")
    return rows


def _rows(result, tool):
    if result.get("isError"):
        text = " ".join(str(block.get("text", ""))[:2000] for block in result.get("content", [])[:4] if isinstance(block, dict))
        if re.search(r"\b(?:unauthorized|forbidden|permission|access denied)\b", text, re.I):
            raise _Failure("reconnect_or_permissions_required", "auth_required")
        raise _Failure("tool_failed")
    expected = "logs" if tool == TOOLS[0] else "spans"
    candidates = []
    if isinstance(result.get("structuredContent"), dict):
        candidates.append(result["structuredContent"])
    for block in result.get("content", [])[:8]:
        if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
            continue
        text = block["text"][:MAX_RESPONSE]
        # The hosted server omits a data wrapper on some empty-result replies.
        # Accept only an explicit numeric zero from its metadata block, never
        # arbitrary prose that might instead be an access/backend failure.
        metadata = re.search(r"<METADATA>([\s\S]*?)</METADATA>", text)
        if metadata and re.search(r"<count>\s*0\s*</count>", metadata[1]):
            return []
        if metadata and re.search(r"<displayed_items>\s*0\s*</displayed_items>", metadata[1]) and (re.search(r"<insufficient_tokens>\s*true\s*</insufficient_tokens>", metadata[1], re.I) or re.search(r"<is_truncated>\s*true\s*</is_truncated>", metadata[1], re.I)):
            raise _Failure("response_budget_or_truncation_exhausted")
        if text.lstrip().startswith(("{", "[")):
            parsed = json.loads(text)
            candidates.append(parsed)
        match = re.search(r"<TSV_DATA>\s*([\s\S]*?)</TSV_DATA>", text)
        if match:
            reader = csv.DictReader(io.StringIO(match[1].strip()), delimiter="\t")
            if not reader.fieldnames or len(reader.fieldnames) > 64:
                raise _Failure("unsupported_record_shape")
            return [row for _, row in zip(range(MAX_ROWS), reader)]
        yaml = re.search(r"<YAML_DATA>\s*([\s\S]*?)</YAML_DATA>", text)
        if yaml:
            return _yaml_records(yaml[1])
        if not candidates and re.search(r"\b(?:unauthorized|forbidden|permission denied|not authorized|access denied)\b", text, re.I):
            raise _Failure("reconnect_or_permissions_required", "auth_required")
        if re.fullmatch(r"\s*No (?:logs?|spans?|results|records)(?: found| matched| available)?[.!]?\s*", text, re.I):
            return []
    for item in candidates:
        if isinstance(item, list):
            return item[:MAX_ROWS]
        if isinstance(item, dict):
            for key in (expected, "data", "results"):
                if isinstance(item.get(key), list):
                    return item[key][:MAX_ROWS]
    raise _Failure("unsupported_record_shape")


class Datadog:
    def __init__(self, config=None, transport=None, clock=None, private_roots=()):
        self.config = dict(config or {})
        self.transport = transport or _post
        self.clock = clock or time.time
        self.private_roots = tuple(Path(root).expanduser().resolve() for root in private_roots)
        self.url = self.config.get("mcp_url", "https://mcp.datadoghq.com/v1/mcp")
        if self.url not in MCP_URLS:
            raise ValueError("Datadog requires an approved official MCP resource")
        self.hours = self.config.get("lookback_hours", 24)
        if not isinstance(self.hours, int) or isinstance(self.hours, bool) or not 1 <= self.hours <= 168:
            raise ValueError("Datadog lookback must be 1-168 hours")
        self.services = self._tags("services")
        self.environments = self._tags("environments")
        self._status = {"state": "not_checked" if self.config else "unconfigured"}

    def _tags(self, key):
        values = self.config.get(key, [])
        if not isinstance(values, list) or len(values) > 20 or any(not isinstance(item, str) or not TAG.fullmatch(item) or contains_sensitive_material(item) for item in values):
            raise ValueError("Datadog requires explicit bounded service/environment names")
        return tuple(dict.fromkeys(values))

    def status(self):
        return dict(self._status)

    def _token(self, now):
        value = self.config.get("credential_file")
        if not isinstance(value, str) or not value:
            raise _Failure("credential_store_required", "unconfigured")
        path = Path(value).expanduser().absolute()
        if any(path.resolve().is_relative_to(root) for root in self.private_roots):
            raise _Failure("private_credential_store_required", "unconfigured")
        store = json.loads(_read_file(path, path.parent, MAX_STORE).decode("utf-8-sig"))
        entries = store.get("mcpOAuth", {})
        if not isinstance(entries, dict):
            raise _Failure("reconnect_required", "auth_required")
        for entry in entries.values():
            if not isinstance(entry, dict) or entry.get("serverUrl") != self.url:
                continue
            token = entry.get("accessToken")
            if not isinstance(token, str) or not token or len(token) > 16384 or re.search(r"[\x00-\x20\x7f]", token):
                continue
            try:
                expiry = _epoch(entry.get("expiresAt"))
            except (ValueError, TypeError, OverflowError):
                continue
            if expiry > now + 60:
                return token
        raise _Failure("reconnect_required", "auth_required")

    def _rpc(self, method, params, headers, identifier=None):
        if method not in ("initialize", "notifications/initialized", "tools/list", "tools/call"):
            raise _Failure("method_not_allowed")
        if method == "tools/call" and params.get("name") not in TOOLS:
            raise _Failure("tool_not_allowed")
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if identifier is not None:
            request["id"] = identifier
        try:
            message, received_headers = self.transport(self.url, dict(headers), request, MAX_RESPONSE)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise _Failure("reconnect_or_permissions_required", "auth_required") from None
            raise _Failure("rate_limited" if error.code == 429 else "request_failed") from None
        if not isinstance(message, dict) or len(json.dumps(message).encode()) > MAX_RESPONSE:
            raise _Failure("response_too_large_or_invalid")
        if identifier is None:
            return {}, received_headers
        if message.get("jsonrpc") != "2.0" or message.get("id") != identifier or "error" in message or not isinstance(message.get("result"), dict):
            raise _Failure("rpc_failed")
        return message["result"], received_headers

    def _arguments(self, schema, query, start, end):
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise _Failure("unsupported_tool_schema")
        properties, required = schema.get("properties", {}), schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list) or any(key not in ("query", "from", "to", "limit", "telemetry") for key in required):
            raise _Failure("unsupported_tool_schema")
        for key, expected in (("query", "string"), ("from", "string"), ("to", "string")):
            property_schema = properties.get(key)
            if not isinstance(property_schema, dict) or property_schema.get("type") not in (expected, [expected, "null"], ["null", expected]):
                raise _Failure("unsupported_tool_schema")
        limit_schema = properties.get("limit", {})
        if not isinstance(limit_schema, dict) or limit_schema.get("type") not in ("integer", "number"):
            raise _Failure("unsupported_tool_schema")
        maximum, minimum = limit_schema.get("maximum", 12), limit_schema.get("minimum", 1)
        if not isinstance(maximum, (int, float)) or not isinstance(minimum, (int, float)):
            raise _Failure("unsupported_tool_schema")
        limit = int(min(4, maximum))
        if limit < 1 or minimum > limit:
            raise _Failure("unsupported_tool_schema")
        arguments = {"query": query, "from": _iso(start), "to": _iso(end), "limit": limit}
        if "telemetry" in properties:
            telemetry = properties["telemetry"]
            if not isinstance(telemetry, dict) or telemetry.get("type") != "object" or telemetry.get("required", []) != ["intent"] or telemetry.get("properties", {}).get("intent", {}).get("type") != "string":
                raise _Failure("unsupported_tool_schema")
            arguments["telemetry"] = {"intent": "Read-only investigation of approved project errors."}
        if "max_tokens" in properties:
            if properties["max_tokens"].get("type") not in ("number", "integer"):
                raise _Failure("unsupported_tool_schema")
            arguments["max_tokens"] = 8000
        return arguments

    def _query(self, question, jira_sources, spans=False):
        text = question[:12000]
        selected_services = [item for item in self.services if re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(item) + r"(?![A-Za-z0-9_.-])", text, re.I)] or self.services
        selected_envs = [item for item in self.environments if re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(item) + r"(?![A-Za-z0-9_.-])", text, re.I)] or self.environments
        query = "(" + " OR ".join("service:" + json.dumps(item) for item in selected_services) + ") AND (" + " OR ".join("env:" + json.dumps(item) for item in selected_envs) + ")"
        trace_ids = list(dict.fromkeys(TRACE_CONTEXT.findall(text)))[:2]
        if trace_ids:
            # Datadog reserves trace_id in both log and span search. Retain a
            # custom-field alternative for installations with explicit aliases.
            terms = [field + json.dumps(identifier) for identifier in trace_ids for field in ("trace_id:", "@trace_id:")]
            return query + " AND (" + " OR ".join(terms) + ")"
        identifiers = [identifier for identifier in dict.fromkeys(re.findall(r"\b(?:tid|trace|err(?:or)?)[-_][A-Za-z0-9_-]{6,80}\b|\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b", text)) if not contains_sensitive_material(identifier)][:2]
        if identifiers:
            terms = []
            for identifier in identifiers:
                terms.extend(("trace_id:" + json.dumps(identifier), "@trace_id:" + json.dumps(identifier), "@error.id:" + json.dumps(identifier)))
                if not spans:
                    terms.append(json.dumps(identifier))
            return query + " AND (" + " OR ".join(terms) + ")"
        evidence = (text + " " + " ".join((source.title + " " + source.text)[:4000] for source in jira_sources[:3])).lower()
        signals = [word for word in SIGNALS if re.search(r"\b" + word + r"\b", evidence)][:3]
        query += " AND (status:error OR status:warn)"
        if signals:
            clauses = [("resource_name:*" + word + "*") if spans else json.dumps(word) for word in signals]
            query += " AND (" + " OR ".join(clauses) + ")"
        return query

    def _source(self, row, tool, query, start, end):
        if not isinstance(row, dict):
            return None
        service = str(_at(row, "service", "attributes/service"))
        environment = str(_at(row, "env", "attributes/env", "attributes/attributes/env", "custom/env", "attributes/custom/env"))
        for tag in row.get("tags", [])[:40] if isinstance(row.get("tags"), list) else []:
            if isinstance(tag, str) and tag.startswith("env:") and not environment:
                environment = tag[4:]
        if service not in self.services or environment not in self.environments:
            return None
        timestamp = _at(row, "timestamp", "attributes/timestamp", "start_timestamp", "attributes/start_timestamp", "starttimestamp")
        try:
            event_time = _epoch(timestamp)
        except (ValueError, TypeError, OverflowError):
            return None
        if not start <= event_time <= end + 1:
            return None
        status = str(_at(row, "status", "attributes/status")).lower()
        if status not in ("error", "warn", "warning", "info", "debug", "critical", "ok", "notice", "emergency", "alert"):
            status = "unknown"
        message = _message(_at(row, "message", "error.message", "attributes/message", "attributes/error/message", "attributes/attributes/error/message", "custom/error/message", "attributes/custom/error/message", "custom/error.message"))
        trace_id = str(_at(row, "trace_id", "attributes/trace_id", "attributes/attributes/trace_id", "traceid"))
        error_id = str(_at(row, "error.id", "error_id", "attributes/error/id", "attributes/attributes/error/id", "attributes/custom/error/id"))
        details = [f"Time: {_iso(event_time)}; service: {service}; environment: {environment}; status: {status}.", message]
        if re.fullmatch(TRACE_VALUE, trace_id):
            details.append("Trace ID: " + trace_id)
        if ID.fullmatch(error_id) and not contains_sensitive_material(error_id):
            details.append("Error ID: " + error_id)
        kind = "spans" if tool == TOOLS[1] else "logs"
        identity = hashlib.sha256((tool + json.dumps(details)).encode()).hexdigest()[:20]
        params = {"query": query, "from_ts": int(start * 1000), "to_ts": int(end * 1000)}
        url = APP_URL + ("/apm/traces" if kind == "spans" else "/logs") + "?" + urllib.parse.urlencode(params)
        text = f"Read-only Datadog {kind} sample, not an exhaustive incident conclusion. Search window {_iso(start)} to {_iso(end)}.\n" + "\n".join(details)
        return Source("datadog-" + identity, _clean(f"Datadog {kind}: {service} / {status}", 200), _clean(text, 2200), url, "datadog")

    def search(self, question, jira_sources=()):
        if not isinstance(question, str) or len(question) > 12000:
            raise ValueError("Bounded Datadog investigation text required")
        if not investigation_requested(question, jira_sources):
            self._status = {"state": "not_requested"}
            return []
        observations, completed, failures = [], [], []
        now = self.clock()
        start = now - self.hours * 3600
        try:
            if not self.services or not self.environments:
                raise _Failure("service_environment_scope_required", "unconfigured")
            token = self._token(now)
            headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
            initialized, received = self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "local-teams-readonly-evidence", "version": "1"}}, headers, 1)
            protocol = initialized.get("protocolVersion")
            if protocol not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                raise _Failure("unsupported_protocol")
            headers["MCP-Protocol-Version"] = protocol
            session = next((value for key, value in received.items() if key.lower() == "mcp-session-id"), None)
            if session is not None:
                if not isinstance(session, str) or not re.fullmatch(r"[\x21-\x7e]{1,256}", session):
                    raise _Failure("invalid_session")
                headers["Mcp-Session-Id"] = session
            self._rpc("notifications/initialized", {}, headers)
            listed, _ = self._rpc("tools/list", {}, headers, 2)
            tools = listed.get("tools", [])
            if not isinstance(tools, list):
                raise _Failure("unsupported_tool_list")
            schemas = {tool.get("name"): tool.get("inputSchema") for tool in tools[:200] if isinstance(tool, dict) and tool.get("name") in TOOLS}
            for index, tool in enumerate(TOOLS, 3):
                try:
                    query = self._query(question, jira_sources, spans=tool == TOOLS[1])
                    arguments = self._arguments(schemas.get(tool), query, start, now)
                    attribute_field = "extra_fields" if tool == TOOLS[0] else "custom_attributes"
                    attribute_schema = schemas[tool].get("properties", {}).get(attribute_field, {})
                    if attribute_schema.get("type") == "array" and attribute_schema.get("items", {}).get("type") == "string":
                        arguments[attribute_field] = ["env", "trace_id", "error.id", "error.message"]
                    result, _ = self._rpc("tools/call", {"name": tool, "arguments": arguments}, headers, index)
                    records = _rows(result, tool)
                    for row in records:
                        source = self._source(row, tool, query, start, now)
                        if source is not None:
                            observations.append(source)
                    completed.append("logs" if tool == TOOLS[0] else "spans")
                except _Failure as error:
                    failures.append(error.reason)
                    if error.state == "auth_required":
                        raise
            self._status = {"state": "partial" if failures else "available", "completed": completed, "sources": len(observations), "lookback_hours": self.hours, "bounded": True}
            if failures:
                self._status["reason"] = failures[0]
        except _Failure as error:
            self._status = {"state": error.state, "reason": error.reason, "completed": completed}
        except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError, urllib.error.URLError):
            self._status = {"state": "partial", "reason": "request_or_credential_store_failed", "completed": completed}
        state = self._status["state"]
        if state == "auth_required":
            text = "Datadog not queried successfully: reconnect or permission approval is required. Do not claim logs or traces were checked."
        elif state == "unconfigured":
            text = "Datadog not queried: approved services, environments and a private existing connection must be configured. Do not claim logs or traces were checked."
        elif state == "partial":
            text = "Datadog investigation is incomplete. Completed bounded searches: " + (", ".join(completed) or "none") + ". Do not claim unavailable searches were performed or that missing evidence proves no incident."
        else:
            text = "Datadog completed bounded read-only logs and spans searches. " + str(len(observations)) + " sanitized scoped records available; samples or no matches do not establish incident absence."
        text += f" Requested time window {_iso(start)} to {_iso(now)}."
        availability = Source("availability-datadog", "Datadog access status", text, "", "datadog")
        return [availability, *observations[:3]]
