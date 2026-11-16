"""Connection doctor: health checks and owner-authorized reconnects for native runs.

Owner requirement (2026-11-04): the bot reconnects disconnected connections instead of failing.
Nothing here writes Claude Code's own credential store. Each configured OAuth MCP connection
(connections.oauth_servers; none by default) uses the bot's own
OAuth 2.1 client (RFC 9728/8414 discovery, RFC 7591 registration, PKCE S256 on a 127.0.0.1 loopback,
RFC 8707 resource binding); its tokens live DPAPI-encrypted in the bot's private directory and reach
native runs through ``native_mcp_overrides`` (an ``--mcp-config`` server plus one environment value).
AWS SSO uses ``aws sso login --no-browser``. Interactive steps (Console sign-in with the emailed code
read from the owner's Outlook, consent, SSO approval) are completed by a ``claude -p --chrome`` child
that follows the owner's saved procedures and closes its own tab group. Every reconnect is rate
limited, written to the native audit without secrets, and reported honestly when a step needs the
owner. No authorization code, token, verifier, URL query or child transcript is ever logged.

Native wiring: ``ensure_connections(config, needs, private_dir=...)`` before a run, then
``native_mcp_overrides(private_dir, config)`` for the run's ``--mcp-config`` and environment.
"""
from __future__ import annotations

import base64
from contextlib import closing
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse

from . import graph
from .knowledge import _has_symlink
from .native_audit import NativeAudit, NativeAuditError
from . import org_profile
from .owned_process import owned_process


DEFAULT_AWS_SERVER = 'cloudwatch'
TOKEN_ENVIRONMENT = 'UTOPIA_MCP_TOKEN'
STATUS_CACHE_SECONDS = 60
STATUS_TIMEOUT_SECONDS = 150
CHROME_TIMEOUT_SECONDS = 420
CALLBACK_GRACE_SECONDS = 20
SSO_URL_WAIT_SECONDS = 60
SSO_EXIT_WAIT_SECONDS = 120
STS_TIMEOUT_SECONDS = 45
REFRESH_MARGIN_SECONDS = 120
OVERRIDE_MIN_LIFETIME_SECONDS = 600
RECONNECTS_PER_HOUR_DEFAULT, RECONNECTS_PER_HOUR_MAXIMUM = 3, 6
MAX_METADATA_BYTES = 256 * 1024
MAX_CHILD_OUTPUT_BYTES = 256 * 1024
MAX_SCOPES = 20
CALLBACK_PATH = '/callback'
CLIENT_NAME = 'Teams assistant connection doctor'
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})

_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
_SCOPE = re.compile(r'[A-Za-z0-9:._-]{1,64}\Z')
_PROFILE = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
_EMAIL = re.compile(r'[A-Za-z0-9_.+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\Z')
_ERROR_CODE = re.compile(r'[a-z_]{1,40}\Z')
_TOKEN_TEXT = re.compile(r'[\x21-\x7e]{1,16000}\Z')
_STATUS_LINE = re.compile(r'^(?P<name>[^:\n]{1,120}): (?P<target>.*) - (?P<mark>✔|!|✘|⏸|○|…)\s*(?P<label>[^—\n]*)', re.M)
_RESOURCE_METADATA = re.compile(r'resource_metadata="([^"]{1,2000})"')
_SSO_URL = re.compile(r'https://[^\s"\'<>]{1,4000}')
_SSO_HOST = re.compile(r'(?:oidc|device\.sso|portal\.sso)\.[a-z0-9-]{1,30}\.amazonaws\.com|[a-z0-9-]{1,63}\.awsapps\.com\Z')
_USER_CODE = re.compile(r'\b[A-Z0-9]{4}-[A-Z0-9]{4}\b')
_VERDICT = re.compile(r'^\s*RESULT:\s*([a-z_]{1,40})\s*$', re.M)
_SSO_EXPIRED = re.compile(r'sso|token has expired|session (?:has )?expired|refresh failed|login', re.I)

STATES = ('ok', 'reconnected', 'needs_owner', 'rate_limited', 'busy', 'unsupported', 'disabled', 'failed')
CHROME_VERDICTS = {
    'approved': 'The browser procedure reported approval.',
    'credentials_requested': 'The sign-in asked for a password or other credentials the procedure never types.',
    'mfa_required': 'The sign-in asked for a multi-factor prompt the procedure cannot satisfy.',
    'otp_unavailable': 'The emailed one-time code could not be found in the owner\'s Outlook.',
    'consent_missing': 'The consent page did not appear as expected.',
    'chrome_unavailable': 'The Chrome extension was not reachable.',
    'page_error': 'The sign-in page showed an error.',
    'no_verdict': 'The browser procedure ended without a result.',
}
OWNER_VERDICTS = frozenset({'credentials_requested', 'mfa_required', 'otp_unavailable', 'chrome_unavailable'})


class ConnectionDoctorError(Exception):
    """Fixed, secret-free failure naming the step that failed."""

    def __init__(self, step, message, *, state='failed'):
        super().__init__(message)
        self.step, self.state = step, state


class ReconnectRequired(ConnectionDoctorError):
    def __init__(self, message='The connection has no usable sign-in; a reconnect is required.'):
        super().__init__('token', message, state='needs_owner')


# ---------------------------------------------------------------- health


_status_cache = {}
_status_cache_lock = threading.Lock()
_STATUS_LABELS = {'✔': 'connected', '!': 'needs_auth', '✘': 'failed', '⏸': 'pending', '○': 'disabled', '…': 'pending'}


def parse_mcp_list(text):
    """``claude mcp list`` output → {name: {'state', 'transport', 'host'}}; commands, arguments and error text are dropped."""
    servers = {}
    for match in _STATUS_LINE.finditer(text or ''):
        name, target = match['name'].strip(), match['target'].strip()
        state = _STATUS_LABELS[match['mark']]
        if state == 'needs_auth' and 'auth' not in match['label'].lower():
            state = 'unknown'
        transport = 'http' if target.endswith('(HTTP)') or target.startswith('https://') else 'sse' if target.endswith('(SSE)') else 'stdio'
        host = urllib.parse.urlsplit(target.split(' ')[0]).hostname if target.startswith(('http://', 'https://')) else None
        servers[name] = {'state': state, 'transport': transport, 'host': host}
    return servers


def _claude_environment():
    from .native_agent import claude_environment  # Lazy: native_agent imports heavy run machinery.
    return claude_environment()


def mcp_status(cwd, *, command=('claude',), runner=None, clock=time.monotonic, refresh=False):
    """Per-server health from ``claude mcp list`` in ``cwd``, cached ~60 s per directory; never secrets."""
    key = str(Path(cwd).absolute())
    with _status_cache_lock:
        cached = _status_cache.get(key)
        if cached and not refresh and clock() - cached[0] < STATUS_CACHE_SECONDS:
            return {name: dict(value) for name, value in cached[1].items()}
    run = runner or (lambda args, cwd: subprocess.run(args, cwd=cwd, env=_claude_environment(), stdin=subprocess.DEVNULL,
                                                       capture_output=True, encoding='utf-8', errors='replace',
                                                       timeout=STATUS_TIMEOUT_SECONDS).stdout)
    try:
        servers = parse_mcp_list(run([*command, 'mcp', 'list'], key))
    except (OSError, subprocess.SubprocessError):
        raise ConnectionDoctorError('status', 'Claude MCP health could not be read.') from None
    with _status_cache_lock:
        _status_cache[key] = (clock(), servers)
    return {name: dict(value) for name, value in servers.items()}


def _project_matches(key, cwd):
    return os.path.normcase(os.path.normpath(str(key))) == os.path.normcase(os.path.normpath(str(cwd)))


def mcp_server_definition(name, cwd, *, home=None):
    """Read-only lookup of one server in the owner's Claude config (project scope first); only type, url and AWS profile."""
    try:
        config = json.loads((Path(home or Path.home()) / '.claude.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    scopes = [project.get('mcpServers') or {} for key, project in (config.get('projects') or {}).items()
              if isinstance(project, dict) and _project_matches(key, cwd)]
    for servers in [*scopes, config.get('mcpServers') or {}]:
        server = servers.get(name) if isinstance(servers, dict) else None
        if isinstance(server, dict):
            environment = server.get('env') if isinstance(server.get('env'), dict) else {}
            return {'type': server.get('type') or 'stdio', 'url': server.get('url') if isinstance(server.get('url'), str) else None,
                    'aws_profile': environment.get('AWS_PROFILE') if isinstance(environment.get('AWS_PROFILE'), str) else None}
    return None


# ---------------------------------------------------------------- HTTP and discovery


def _endpoint(url, step):
    """https, or plain http only to this machine; no credentials, fragments or whitespace."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
    except (TypeError, ValueError, AttributeError):
        host = parts = None
    if (not isinstance(url, str) or len(url) > 2000 or any(character.isspace() for character in url) or parts is None or not host
            or parts.username or parts.password or parts.fragment
            or not (parts.scheme == 'https' or parts.scheme == 'http' and host in LOOPBACK_HOSTS)):
        raise ConnectionDoctorError(step, 'The ' + step.replace('_', ' ') + ' returned an unusable endpoint address.')
    return url


def _origin(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme + '://' + parts.netloc


def _well_known(url, suffix):
    """RFC 8414 §3.1 / RFC 9728 §3.1 path insertion."""
    path = urllib.parse.urlsplit(url).path.rstrip('/')
    return _origin(url) + '/.well-known/' + suffix + path


def _call(transport, method, url, step, *, headers=None, form=None, payload=None):
    body = None
    headers = {'Accept': 'application/json', **(headers or {})}
    if form is not None:
        body, headers['Content-Type'] = urllib.parse.urlencode(form).encode('ascii'), 'application/x-www-form-urlencoded'
    elif payload is not None:
        body, headers['Content-Type'] = json.dumps(payload).encode('utf-8'), 'application/json'
    try:
        status, response_headers, raw = transport(method, url, headers=headers, body=body, timeout=30)
    except Exception:
        raise ConnectionDoctorError(step, 'The ' + step.replace('_', ' ') + ' request did not complete.') from None
    if not isinstance(status, int) or not isinstance(raw, bytes) or len(raw) > MAX_METADATA_BYTES:
        raise ConnectionDoctorError(step, 'The ' + step.replace('_', ' ') + ' returned an invalid response.')
    try:
        document = json.loads(raw) if raw else None
    except (ValueError, UnicodeError):
        document = None
    return status, {str(key).lower(): str(value) for key, value in (response_headers or {}).items()}, document


def _strings(value, pattern=None, limit=32):
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value[:limit] if isinstance(item, str) and (pattern is None or pattern.fullmatch(item)))


@dataclass(frozen=True)
class OAuthMetadata:
    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    scopes: tuple
    grant_types: tuple
    response_types: tuple
    code_challenge_methods: tuple
    token_auth_methods: tuple
    issuer_parameter_supported: bool

    def unsupported_step(self, *, has_client_id=False):
        """None when the bot's public PKCE flow fits; otherwise the exact unsupported step."""
        if 'code' not in self.response_types:
            return 'The authorization server does not offer the authorization-code response type.'
        if 'authorization_code' not in self.grant_types:
            return 'The authorization server does not offer the authorization_code grant.'
        if 'S256' not in self.code_challenge_methods:
            return 'The authorization server does not advertise PKCE S256; the bot never runs a code flow without it.'
        if 'none' not in self.token_auth_methods:
            return 'The token endpoint requires client authentication; the bot only uses public (secretless) clients.'
        if not self.registration_endpoint and not has_client_id:
            return 'Dynamic client registration (RFC 7591) is not offered; configure a pre-registered public client_id.'
        return None

    def summary(self):
        return {'resource': self.resource, 'issuer': self.issuer, 'authorization_endpoint': self.authorization_endpoint,
                'token_endpoint': self.token_endpoint, 'registration_endpoint': self.registration_endpoint,
                'scopes_supported': list(self.scopes), 'grant_types_supported': list(self.grant_types),
                'response_types_supported': list(self.response_types),
                'code_challenge_methods_supported': list(self.code_challenge_methods),
                'token_endpoint_auth_methods_supported': list(self.token_auth_methods),
                'authorization_response_iss_parameter_supported': self.issuer_parameter_supported,
                'unsupported_step': self.unsupported_step()}


def _resource_metadata_url(resource, transport):
    """RFC 9728 §5.1 challenge first (same origin only), then the well-known locations."""
    status, headers, _ = _call(transport, 'GET', resource, 'discovery', headers={'Accept': 'application/json, text/event-stream'})
    candidates = []
    match = _RESOURCE_METADATA.search(headers.get('www-authenticate', '')) if status == 401 else None
    if match and _origin(match[1]) == _origin(resource):
        candidates.append(match[1])
    candidates += [_well_known(resource, 'oauth-protected-resource'), _origin(resource) + '/.well-known/oauth-protected-resource']
    return list(dict.fromkeys(candidates))


def discover(resource, *, transport=None):
    """Discover the protected resource's authorization server; raises with the failing step."""
    transport = transport or graph.default_transport
    resource = _endpoint(resource, 'discovery')
    protected = None
    for url in _resource_metadata_url(resource, transport):
        status, _, document = _call(transport, 'GET', _endpoint(url, 'discovery'), 'discovery')
        if status == 200 and isinstance(document, dict):
            protected = document
            break
    if protected is None:
        raise ConnectionDoctorError('discovery', 'The resource publishes no OAuth protected-resource metadata (RFC 9728).', state='unsupported')
    if str(protected.get('resource', '')).rstrip('/') != resource.rstrip('/'):
        raise ConnectionDoctorError('discovery', 'The protected-resource metadata names a different resource.')
    servers = _strings(protected.get('authorization_servers'))
    if not servers:
        raise ConnectionDoctorError('discovery', 'The protected-resource metadata names no authorization server.', state='unsupported')
    issuer = _endpoint(servers[0], 'discovery')
    authorization = None
    for url in (_well_known(issuer, 'oauth-authorization-server'), _well_known(issuer, 'openid-configuration'),
                issuer.rstrip('/') + '/.well-known/openid-configuration'):
        status, _, document = _call(transport, 'GET', url, 'discovery')
        if status == 200 and isinstance(document, dict):
            authorization = document
            break
    if authorization is None:
        raise ConnectionDoctorError('discovery', 'The authorization server publishes no RFC 8414 metadata.', state='unsupported')
    if str(authorization.get('issuer', '')).rstrip('/') != issuer.rstrip('/'):
        raise ConnectionDoctorError('discovery', 'The authorization server metadata names a different issuer.')
    registration = authorization.get('registration_endpoint')
    return OAuthMetadata(
        resource=resource, issuer=authorization['issuer'],
        authorization_endpoint=_endpoint(authorization.get('authorization_endpoint'), 'discovery'),
        token_endpoint=_endpoint(authorization.get('token_endpoint'), 'discovery'),
        registration_endpoint=_endpoint(registration, 'discovery') if registration else None,
        scopes=_strings(protected.get('scopes_supported') or authorization.get('scopes_supported'), _SCOPE, MAX_SCOPES),
        grant_types=_strings(authorization.get('grant_types_supported')) or ('authorization_code', 'implicit'),
        response_types=_strings(authorization.get('response_types_supported')),
        code_challenge_methods=_strings(authorization.get('code_challenge_methods_supported')),
        token_auth_methods=_strings(authorization.get('token_endpoint_auth_methods_supported')) or ('client_secret_basic',),
        issuer_parameter_supported=authorization.get('authorization_response_iss_parameter_supported') is True)


# ---------------------------------------------------------------- loopback redirect


class LoopbackReceiver:
    """One-shot 127.0.0.1 redirect listener; exact path, state and (RFC 9207) issuer are verified.

    A mismatched request is answered 400 and ignored, so a stray local request can neither
    complete nor cancel the genuine sign-in.
    """

    def __init__(self, state, issuer, *, require_issuer=False):
        self._state, self._issuer, self._require_issuer = state, issuer, require_issuer
        self._results = queue.Queue(maxsize=1)
        self.rejected = 0
        receiver = self

        class Server(HTTPServer):
            def handle_error(self, request, client_address):
                pass  # Never emit callback diagnostics: they would carry authorization codes.

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def do_GET(self):
                receiver._handle(self)

        self._server = Server(('127.0.0.1', 0), Handler)
        self._server.timeout = 0.2
        self.redirect_uri = 'http://127.0.0.1:' + str(self._server.server_port) + CALLBACK_PATH
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._serve, name='oauth-loopback', daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exception):
        self._closed.set()
        self._thread.join(timeout=5)
        self._server.server_close()

    def _serve(self):
        while not self._closed.is_set() and self._results.empty():
            self._server.handle_request()

    @staticmethod
    def _reply(handler, status, text):
        handler.send_response(status)
        handler.send_header('Content-Type', 'text/plain; charset=utf-8')
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Referrer-Policy', 'no-referrer')
        handler.end_headers()
        handler.wfile.write(text.encode('utf-8'))

    def _handle(self, handler):
        parsed = urllib.parse.urlsplit(handler.path)
        if parsed.path != CALLBACK_PATH or len(handler.path) > 16384:
            self.rejected += 1
            return self._reply(handler, 404, 'Not found.')
        try:
            values = urllib.parse.parse_qs(parsed.query, max_num_fields=16)
        except ValueError:
            values = {}
        state = values.get('state', [])
        issuer = values.get('iss', [])
        if (len(state) != 1 or not secrets.compare_digest(state[0].encode('utf-8'), self._state.encode('ascii'))
                or len(issuer) > 1 or issuer and issuer[0].rstrip('/') != self._issuer.rstrip('/')
                or self._require_issuer and not issuer):
            self.rejected += 1
            return self._reply(handler, 400, 'Connection state did not match. Close this tab.')
        code, error = values.get('code', []), values.get('error', [])
        if len(error) == 1 or len(code) != 1 or not 0 < len(code[0]) <= 8192:
            reason = error[0] if len(error) == 1 and _ERROR_CODE.fullmatch(error[0]) else 'invalid_callback'
            self._offer(('error', reason))
            return self._reply(handler, 200, 'The connection was not approved. You can close this tab.')
        self._offer(('code', code[0]))
        self._reply(handler, 200, 'Connection received. You can close this tab.')

    def _offer(self, result):
        try:
            self._results.put_nowait(result)
        except queue.Full:
            pass

    def wait(self, timeout):
        """The authorization code; raises with a fixed reason otherwise."""
        try:
            kind, value = self._results.get(timeout=timeout)
        except queue.Empty:
            detail = ' A callback with a mismatched state was rejected.' if self.rejected else ''
            raise ConnectionDoctorError('callback', 'No authorization callback arrived.' + detail) from None
        if kind == 'error':
            raise ConnectionDoctorError('callback', 'The authorization server returned ' + value + '.',
                                        state='needs_owner' if value in ('access_denied', 'consent_required', 'login_required') else 'failed')
        return value


def pkce_pair():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    return verifier, challenge


# ---------------------------------------------------------------- OAuth MCP connection


def _slug(name):
    return re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:60] or 'server'


def token_environment_name(server):
    """The child-only environment variable that carries one server's bearer token in the generated MCP config."""
    return TOKEN_ENVIRONMENT + '_' + _slug(server).replace('-', '_').upper()


class OAuthConnection:
    """Bot-owned OAuth client and tokens for one MCP server, kept DPAPI-encrypted in the private directory."""

    def __init__(self, name, resource, private_dir, *, scopes=None, client_id=None, transport=None,
                 vault_adapter=None, clock=time.time):
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ConnectionDoctorError('configuration', 'The OAuth server name is invalid.')
        self.name, self.resource = name, _endpoint(resource, 'configuration')
        self.scopes = tuple(scope for scope in (scopes or ()) if isinstance(scope, str) and _SCOPE.fullmatch(scope))[:MAX_SCOPES]
        self.configured_client_id = client_id if isinstance(client_id, str) and 0 < len(client_id) <= 200 else None
        self.transport = transport or graph.default_transport
        self.vault = graph.TokenVault(Path(private_dir) / ('connection-' + _slug(name) + '.vault'), adapter=vault_adapter)
        self.clock = clock

    def _load(self):
        try:
            value = self.vault.load()
        except graph.ApiError:
            raise ConnectionDoctorError('vault', 'The private connection vault could not be read.') from None
        return value if value.get('resource') == self.resource else {}

    def _save(self, value):
        try:
            self.vault.save({**value, 'resource': self.resource})
        except graph.ApiError:
            raise ConnectionDoctorError('vault', 'The private connection vault could not be saved.') from None

    def _lock(self, timeout=35):
        return graph._vault_lock(self.vault.path, timeout=timeout)

    def _client(self, metadata, saved):
        """Reuse the registered client for this issuer, else register one (RFC 7591)."""
        if self.configured_client_id:
            return self.configured_client_id
        if saved.get('issuer') == metadata.issuer and isinstance(saved.get('client_id'), str):
            return saved['client_id']
        scopes = self.requested_scopes(metadata)
        # The authorization server accepts any loopback port for an IP-literal redirect (RFC 8252 §7.3).
        status, _, document = _call(self.transport, 'POST', metadata.registration_endpoint, 'registration', payload={
            'client_name': CLIENT_NAME, 'redirect_uris': ['http://127.0.0.1' + CALLBACK_PATH],
            'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'],
            'token_endpoint_auth_method': 'none', **({'scope': ' '.join(scopes)} if scopes else {})})
        if status not in (200, 201) or not isinstance(document, dict) or not isinstance(document.get('client_id'), str) \
                or not 0 < len(document['client_id']) <= 200:
            raise ConnectionDoctorError('registration', 'Dynamic client registration was refused.')
        if document.get('client_secret'):
            raise ConnectionDoctorError('registration', 'The server issued a confidential client; only public clients are supported.',
                                        state='unsupported')
        self._save({'issuer': metadata.issuer, 'client_id': document['client_id']})
        return document['client_id']

    def requested_scopes(self, metadata):
        """Configured scopes, else every scope the resource advertises (owner decision 2026-11-04)."""
        return self.scopes or metadata.scopes

    def _token_request(self, metadata, form, previous):
        status, _, document = _call(self.transport, 'POST', metadata.token_endpoint, 'token_exchange',
                                    form={**form, 'resource': self.resource})
        if status == 400 and isinstance(document, dict) and document.get('error') == 'invalid_grant':
            self._save({key: previous[key] for key in ('issuer', 'client_id') if key in previous})
            raise ReconnectRequired('The saved sign-in was revoked or expired; a reconnect is required.')
        if status != 200 or not isinstance(document, dict):
            raise ConnectionDoctorError('token_exchange', 'The token endpoint refused the request.')
        access, refresh = document.get('access_token'), document.get('refresh_token', previous.get('refresh_token'))
        try:
            lifetime = int(document.get('expires_in', 0))
        except (TypeError, ValueError):
            lifetime = 0
        if (not isinstance(access, str) or not _TOKEN_TEXT.fullmatch(access) or str(document.get('token_type', '')).lower() != 'bearer'
                or not 60 <= lifetime <= 172800 or refresh is not None and not (isinstance(refresh, str) and _TOKEN_TEXT.fullmatch(refresh))):
            raise ConnectionDoctorError('token_exchange', 'The token endpoint returned an unusable token.')
        value = {'issuer': metadata.issuer, 'client_id': form['client_id'], 'token_endpoint': metadata.token_endpoint,
                 'access_token': access, 'refresh_token': refresh, 'expires_at': self.clock() + lifetime,
                 'scope': document['scope'] if isinstance(document.get('scope'), str) else ''}
        self._save(value)
        return value

    def connect(self, complete_consent, *, metadata=None, wait_seconds=CALLBACK_GRACE_SECONDS):
        """Full authorization-code + PKCE flow; ``complete_consent(url)`` drives the browser and returns a verdict."""
        metadata = metadata or discover(self.resource, transport=self.transport)
        unsupported = metadata.unsupported_step(has_client_id=bool(self.configured_client_id))
        if unsupported:
            raise ConnectionDoctorError('discovery', unsupported, state='unsupported')
        with self._lock():
            client_id = self._client(metadata, self._load())
            state, (verifier, challenge) = secrets.token_urlsafe(32), pkce_pair()
            scopes = self.requested_scopes(metadata)
            with LoopbackReceiver(state, metadata.issuer, require_issuer=metadata.issuer_parameter_supported) as receiver:
                url = metadata.authorization_endpoint + ('&' if '?' in metadata.authorization_endpoint else '?') + urllib.parse.urlencode({
                    'response_type': 'code', 'client_id': client_id, 'redirect_uri': receiver.redirect_uri, 'state': state,
                    'code_challenge': challenge, 'code_challenge_method': 'S256', 'resource': self.resource,
                    **({'scope': ' '.join(scopes)} if scopes else {})})
                if callable(getattr(complete_consent, 'authorize', None)):
                    from .work_auth import ConsentRequest
                    request = ConsentRequest(metadata.authorization_endpoint, metadata.issuer, client_id,
                        receiver.redirect_uri, state, self.resource, tuple(scopes), challenge)
                    verdict = complete_consent.authorize(url, request)
                else:
                    verdict = complete_consent(url)
                try:
                    # A successful browser run has normally delivered the callback already; a failed one gets a short grace.
                    code = receiver.wait(wait_seconds if verdict == 'approved' else min(wait_seconds, 2))
                except ConnectionDoctorError as error:
                    if verdict in OWNER_VERDICTS:
                        raise ConnectionDoctorError('consent', CHROME_VERDICTS[verdict], state='needs_owner') from None
                    if verdict != 'approved' and error.state == 'failed':
                        raise ConnectionDoctorError('consent', CHROME_VERDICTS.get(verdict, CHROME_VERDICTS['no_verdict'])) from None
                    raise
                redirect_uri = receiver.redirect_uri
            tokens = self._token_request(metadata, {'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri,
                                                    'client_id': client_id, 'code_verifier': verifier}, self._load())
        self.verify(tokens['access_token'])
        return self.status()

    def access_token(self, *, min_lifetime=REFRESH_MARGIN_SECONDS, metadata=None, lock_timeout=35):
        """A bearer token valid for ``min_lifetime`` seconds, refreshing (with rotation) when needed."""
        try:
            with self._lock(lock_timeout):
                return self._fresh_token(min_lifetime, metadata)
        except graph.ApiError:  # Only the lock raises ApiError; vault failures are already converted.
            raise ConnectionDoctorError('token', 'Another reconnect of this connection is in progress.', state='busy') from None

    def _fresh_token(self, min_lifetime, metadata):
        saved = self._load()
        if isinstance(saved.get('access_token'), str) and float(saved.get('expires_at', 0)) > self.clock() + min_lifetime:
            return saved['access_token']
        if not isinstance(saved.get('refresh_token'), str):
            raise ReconnectRequired()
        metadata = metadata or discover(self.resource, transport=self.transport)
        if metadata.issuer != saved.get('issuer') or metadata.token_endpoint != saved.get('token_endpoint'):
            raise ReconnectRequired('The authorization server changed; a reconnect is required.')
        return self._token_request(metadata, {'grant_type': 'refresh_token', 'refresh_token': saved['refresh_token'],
                                              'client_id': saved['client_id']}, saved)['access_token']

    def verify(self, token):
        """Prove the token against the resource itself with an MCP ``initialize``; nothing is read from the reply."""
        status, _, _ = _call(self.transport, 'POST', self.resource, 'verify', headers={
            'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}, payload={
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': CLIENT_NAME, 'version': '1'}}})
        if status != 200:
            raise ConnectionDoctorError('verify', 'The MCP server refused the new token (HTTP ' + str(status) + ').')

    def status(self):
        """Secret-free state: whether a sign-in exists and how long the access token lasts."""
        try:
            saved = self._load()
        except ConnectionDoctorError:
            return {'signed_in': False, 'error': 'vault_unreadable'}
        expires_in = int(float(saved.get('expires_at', 0)) - self.clock()) if saved.get('access_token') else None
        return {'signed_in': bool(saved.get('refresh_token') or saved.get('access_token')), 'registered': bool(saved.get('client_id')),
                'expires_in': expires_in, 'refreshable': bool(saved.get('refresh_token')), 'scope': saved.get('scope', '')}


# ---------------------------------------------------------------- Chrome child procedures


def run_chrome_procedure(prompt, *, command=('claude',), timeout=CHROME_TIMEOUT_SECONDS, environment=None):
    """Run a ``claude -p --chrome`` child with the prompt on stdin; returns a verdict from CHROME_VERDICTS only."""
    arguments = [*command, '-p', '--chrome', '--allowedTools', 'mcp__claude-in-chrome__*', '--output-format', 'text',
                 '--max-turns', '40', '--no-session-persistence']
    output, process, reader = [], None, None
    try:
        with owned_process(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           env=environment if environment is not None else _claude_environment()) as process:
            reader = threading.Thread(target=lambda: output.append(process.stdout.read(MAX_CHILD_OUTPUT_BYTES)), daemon=True)
            reader.start()
            process.stdin.write(prompt.encode('utf-8'))
            process.stdin.close()
            process.wait(timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return 'no_verdict'
    finally:
        if reader is not None:
            reader.join(timeout=5)
        if process is not None:
            process.stdout.close()
    return chrome_verdict(b''.join(output).decode('utf-8', 'replace'))


def chrome_verdict(text):
    """Last ``RESULT: <verdict>`` line; anything unknown is ``no_verdict``. The transcript itself is discarded."""
    verdicts = _VERDICT.findall(text or '')
    return verdicts[-1] if verdicts and verdicts[-1] in CHROME_VERDICTS else 'no_verdict'


_CLOSING = ('Finally, close every tab you opened so your Claude tab group is gone. Never close, navigate or read tabs outside your '
            'own tab group (the owner\'s own tabs, including his Outlook tab, stay untouched). Never type a password, API key or '
            'secret, and never print or repeat any one-time code, token or URL query. If anything other than these steps appears '
            '(a password field, a multi-factor prompt, a different account, an error), stop instead of improvising. '
            'End your reply with exactly one line: RESULT: <verdict>, where verdict is one of ' + ', '.join(CHROME_VERDICTS) + '.')


def console_consent_prompt(authorize_url, owner_email):
    """Owner-authorized Console sign-in + consent procedure (Console code read from the owner's Outlook)."""
    return ('Owner-authorized maintenance: reconnect the assistant\'s Console MCP connection. Use only the Claude-in-Chrome tools.\n'
            '1. Open a new tab in your own tab group and go to exactly this authorization address:\n' + authorize_url + '\n'
            '2. If a Console sign-in page appears, enter the owner email ' + owner_email + ' and request the emailed one-time code '
            '(never a password). Then open https://outlook.office.com/mail/ in another new tab of YOUR group (the owner is already '
            'signed in), find the newest Console sign-in code email, read its code without opening any other email, return to the '
            'sign-in tab and enter it. If the code email does not arrive within two minutes, verdict otp_unavailable.\n'
            # Owner decision (2026-11-04): the bot's token carries every advertised scope, elevated ones included.
            '3. On the Console consent page (and only there) make sure every requested scope box is ticked, ticking any that are '
            'unticked, then approve. Change no setting on any other page.\n'
            '4. Success is a 127.0.0.1 page saying "Connection received"; verdict approved. "Not approved" or a state mismatch '
            'page is page_error.\n' + _CLOSING)


def aws_sso_prompt(verification_url, user_code=None):
    code_step = (' The page must show the code ' + user_code + '; if it shows a different code, stop with page_error.') if user_code else ''
    return ('Owner-authorized maintenance: approve the owner\'s AWS SSO sign-in that the assistant started. Use only the '
            'Claude-in-Chrome tools.\n1. Open a new tab in your own tab group and go to exactly this address:\n' + verification_url
            + '\n2. The owner\'s existing Microsoft sign-in normally carries the page through. Click Confirm/Allow buttons for the '
            'AWS access request only.' + code_step + ' Never type credentials; if a sign-in form asks for a password, verdict '
            'credentials_requested; a multi-factor prompt is mfa_required.\n3. Success is a "Request approved" page; verdict '
            'approved.\n' + _CLOSING)


# ---------------------------------------------------------------- AWS SSO


def _aws_environment():
    return {**os.environ, 'AWS_PAGER': '', 'NO_COLOR': '1'}


def _pump_lines(stream, lines):
    for line in iter(stream.readline, b''):
        lines.put(line)
    lines.put(None)


class AwsSsoConnection:
    """AWS SSO session for one profile: sts check, ``aws sso login --no-browser`` and browser approval."""

    def __init__(self, profile, *, command=('aws',), runner=None):
        if not isinstance(profile, str) or not _PROFILE.fullmatch(profile):
            raise ConnectionDoctorError('configuration', 'The AWS profile name is invalid.')
        self.profile, self.command = profile, list(command)
        self.runner = runner or (lambda arguments: subprocess.run(arguments, env=_aws_environment(), stdin=subprocess.DEVNULL,
                                                                  capture_output=True, encoding='utf-8', errors='replace',
                                                                  timeout=STS_TIMEOUT_SECONDS))

    def state(self):
        """``ok``, ``expired`` (SSO token needs a login) or ``error``; caller identity is never returned."""
        try:
            result = self.runner([*self.command, 'sts', 'get-caller-identity', '--profile', self.profile, '--output', 'json'])
        except (OSError, subprocess.SubprocessError):
            return 'error'
        if result.returncode == 0:
            return 'ok'
        return 'expired' if _SSO_EXPIRED.search(result.stderr or '') else 'error'

    def reconnect(self, complete_approval):
        """Start the SSO login, hand its verification address to ``complete_approval(url, code)``, verify with sts."""
        lines, process, pump = queue.Queue(), None, None
        arguments = [*self.command, 'sso', 'login', '--profile', self.profile, '--no-browser', '--use-device-code']
        try:
            with owned_process(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               env=_aws_environment()) as process:
                pump = threading.Thread(target=_pump_lines, args=(process.stdout, lines), daemon=True)
                pump.start()
                url, code = self._verification(lines)
                verdict = complete_approval(url, code)
                try:
                    process.wait(timeout=SSO_EXIT_WAIT_SECONDS if verdict == 'approved' else 5)
                except subprocess.TimeoutExpired:
                    pass
        except (OSError, subprocess.SubprocessError):
            raise ConnectionDoctorError('sso_login', 'The AWS SSO login command could not run.') from None
        finally:
            if pump is not None:
                pump.join(timeout=5)
            if process is not None:
                process.stdout.close()
        if self.state() == 'ok':
            return 'ok'
        if verdict in OWNER_VERDICTS:
            raise ConnectionDoctorError('sso_approval', CHROME_VERDICTS[verdict], state='needs_owner')
        raise ConnectionDoctorError('sso_approval', CHROME_VERDICTS.get(verdict, CHROME_VERDICTS['no_verdict'])
                                    + ' AWS SSO is still not signed in.')

    @staticmethod
    def _verification(lines):
        deadline, url, code = time.monotonic() + SSO_URL_WAIT_SECONDS, None, None
        while url is None and time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            text = line.decode('utf-8', 'replace')
            code = code or (_USER_CODE.search(text) or [None])[0]
            for candidate in _SSO_URL.findall(text):
                if _SSO_HOST.fullmatch(urllib.parse.urlsplit(candidate).hostname or ''):
                    url = candidate
                    break
        if url is None:
            raise ConnectionDoctorError('sso_login', 'AWS SSO login printed no recognised verification address.')
        # A device-code prompt prints its code after the address; collect it briefly.
        while code is None:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                break
            if line is None:
                break
            code = (_USER_CODE.search(line.decode('utf-8', 'replace')) or [None])[0]
        return url, code


# ---------------------------------------------------------------- policy


class ReconnectPolicy:
    """Durable per-connection attempt window (default 3 per hour) shared by every local process."""

    def __init__(self, private_dir, limit_per_hour=RECONNECTS_PER_HOUR_DEFAULT, clock=time.time):
        self.path, self.limit, self.clock = Path(private_dir) / 'connection-reconnects.sqlite3', limit_per_hour, clock
        if _has_symlink(self.path):
            raise ConnectionDoctorError('policy', 'The reconnect policy state cannot use a linked file.')

    def reserve(self, connection):
        """(True, 0) and records the attempt, or (False, seconds until the next attempt is allowed)."""
        now = self.clock()
        try:
            with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as database:
                database.execute('CREATE TABLE IF NOT EXISTS attempts (connection TEXT NOT NULL, at REAL NOT NULL)')
                database.execute('BEGIN IMMEDIATE')
                database.execute('DELETE FROM attempts WHERE at < ?', (now - 86400,))
                recent = [row[0] for row in database.execute(
                    'SELECT at FROM attempts WHERE connection = ? AND at > ? ORDER BY at', (connection, now - 3600))]
                if len(recent) >= self.limit:
                    database.execute('COMMIT')
                    return False, max(1, int(recent[0] + 3600 - now))
                database.execute('INSERT INTO attempts VALUES (?, ?)', (connection, now))
                database.execute('COMMIT')
                return True, 0
        except sqlite3.Error:
            raise ConnectionDoctorError('policy', 'Reconnect policy state is unavailable; reconnects are held.') from None


@dataclass(frozen=True)
class ConnectionSettings:
    workspace: str
    owner_email: str | None
    reconnect_enabled: bool
    reconnects_per_hour: int
    oauth_servers: dict
    aws_server: str
    aws_profile: str | None
    claude_command: tuple
    aws_command: tuple

    @classmethod
    def from_config(cls, config, *, home=None):
        """Validate the ``connections`` section; unknown or malformed settings fail closed."""
        section = config.get('connections', {}) if isinstance(config, dict) else {}
        allowed = {'workspace', 'owner_email', 'reconnect', 'reconnects_per_hour', 'oauth_servers', 'aws_server', 'aws_profile',
                   'claude_command', 'aws_command', 'bot_aliases'}
        if not isinstance(section, dict) or set(section) - allowed:
            raise ConnectionDoctorError('configuration', 'Connection settings contain unsupported keys.')
        behavior = config.get('reply_behavior') if isinstance(config.get('reply_behavior'), dict) else {}
        workspace = section.get('workspace') or behavior.get('native_workspace') or str(Path(home or Path.home()))
        email = section.get('owner_email')
        if email is not None and not (isinstance(email, str) and _EMAIL.fullmatch(email)):
            raise ConnectionDoctorError('configuration', 'The owner email setting is not a valid address.')
        limit = section.get('reconnects_per_hour', RECONNECTS_PER_HOUR_DEFAULT)
        if type(limit) is not int or not 1 <= limit <= RECONNECTS_PER_HOUR_MAXIMUM:
            raise ConnectionDoctorError('configuration', 'reconnects_per_hour must be 1 to ' + str(RECONNECTS_PER_HOUR_MAXIMUM) + '.')
        servers = section.get('oauth_servers', {})   # No organization server is assumed; each is configured.
        if not isinstance(servers, dict) or len(servers) > 8 or any(
                not _NAME.fullmatch(str(name)) or not isinstance(value, dict) or set(value) - {'url', 'scopes', 'client_id'}
                for name, value in servers.items()):
            raise ConnectionDoctorError('configuration', 'oauth_servers must map server names to {url, scopes, client_id}.')
        commands = {}
        for key, default in (('claude_command', ['claude']), ('aws_command', ['aws'])):
            value = section.get(key, default)
            if not isinstance(value, list) or not value or any(not isinstance(item, str) or not item for item in value):
                raise ConnectionDoctorError('configuration', key + ' must be a non-empty list of strings.')
            commands[key] = tuple(value)
        aws_server = section.get('aws_server', DEFAULT_AWS_SERVER)
        if not isinstance(aws_server, str) or not _NAME.fullmatch(aws_server):
            raise ConnectionDoctorError('configuration', 'aws_server must be an MCP server name.')
        return cls(workspace=str(workspace), owner_email=email, reconnect_enabled=section.get('reconnect', True) is not False,
                   reconnects_per_hour=limit, oauth_servers=dict(servers), aws_server=aws_server,
                   aws_profile=section.get('aws_profile'), **commands)


# ---------------------------------------------------------------- doctor


class ConnectionDoctor:
    """Checks the connections a native run needs and reconnects the ones it has an authorized procedure for."""

    def __init__(self, settings, private_dir, *, home=None, transport=None, vault_adapter=None, chrome=None,
                 aws_runner=None, status=None, clock=time.time, consent_driver=None, aws_approval=None,
                 status_label='Claude', verify_oauth=False):
        self.settings, self.home, self.clock = settings, home, clock
        self.private_dir = Path(private_dir)
        if not self.private_dir.is_absolute() or _has_symlink(self.private_dir):
            raise ConnectionDoctorError('configuration', 'The connection private directory must be a safe absolute path.')
        self.private_dir.mkdir(parents=True, exist_ok=True)
        self.transport, self.vault_adapter, self.aws_runner = transport, vault_adapter, aws_runner
        self.chrome = chrome or (lambda prompt: run_chrome_procedure(prompt, command=settings.claude_command))
        self.status = status or (lambda: mcp_status(settings.workspace, command=settings.claude_command))
        self.consent_driver, self.aws_approval = consent_driver, aws_approval
        self.status_label, self.verify_oauth = status_label, verify_oauth
        self.policy = ReconnectPolicy(self.private_dir, settings.reconnects_per_hour, clock)

    def oauth_connection(self, name):
        options = self.settings.oauth_servers[name]
        url = options.get('url') or (mcp_server_definition(name, self.settings.workspace, home=self.home) or {}).get('url')
        if not url:
            raise ConnectionDoctorError('configuration', 'No URL is configured for this OAuth server.', state='unsupported')
        return OAuthConnection(name, url, self.private_dir, scopes=options.get('scopes'), client_id=options.get('client_id'),
                               transport=self.transport, vault_adapter=self.vault_adapter, clock=self.clock)

    def aws_connection(self):
        profile = self.settings.aws_profile or (mcp_server_definition(self.settings.aws_server, self.settings.workspace,
                                                                      home=self.home) or {}).get('aws_profile')
        if not profile:
            raise ConnectionDoctorError('configuration', 'No AWS profile is configured for the CloudWatch server.', state='unsupported')
        return AwsSsoConnection(profile, command=self.settings.aws_command, runner=self.aws_runner)

    def ensure(self, needs):
        """Report for each needed connection: state (see STATES), action taken, failing step and a fixed detail."""
        results = [self._ensure_one(name) for name in dict.fromkeys(needs)]
        return {'ok': all(result['state'] in ('ok', 'reconnected') for result in results), 'connections': results}

    def _ensure_one(self, name):
        result = {'name': name, 'kind': 'status', 'state': 'failed', 'action': 'checked', 'step': None, 'detail': ''}
        try:
            if name in self.settings.oauth_servers:
                result['kind'] = 'oauth'
                connection = self.oauth_connection(name)
                try:
                    token = connection.access_token()
                    if self.verify_oauth:
                        connection.verify(token)
                    return {**result, 'state': 'ok', 'detail': 'Bot-owned sign-in is valid.'}
                except ReconnectRequired:
                    if not self.settings.owner_email:
                        return {**result, 'state': 'needs_owner', 'step': 'configuration',
                                'detail': 'A reconnect is required but the owner email for the Console sign-in is not configured.'}
                    return self._reconnect(result, lambda: connection.connect(self.consent_driver or self._console_consent))
            if name == self.settings.aws_server:
                result['kind'] = 'aws_sso'
                connection = self.aws_connection()
                state = connection.state()
                if state == 'ok':
                    return {**result, 'state': 'ok', 'detail': 'AWS SSO session is valid.'}
                if state != 'expired':
                    return {**result, 'step': 'sts', 'detail': 'AWS identity check failed for a reason other than an expired SSO session.'}
                if self.aws_approval is False:
                    return {**result, 'state': 'unsupported', 'step': 'existing_session_device_approval',
                            'detail': 'AWS SSO is expired; deterministic existing-session AWS device approval is unavailable in the bounded consent driver. Other connections remain usable.'}
                return self._reconnect(result, lambda: connection.reconnect(
                    self.aws_approval or (lambda url, code: self.chrome(aws_sso_prompt(url, code)))))
            health = self.status().get(name)
            if health is None:
                return {**result, 'state': 'unsupported', 'detail': 'This server is not configured for the workspace.'}
            if health['state'] in ('connected', 'pending'):
                return {**result, 'state': 'ok', 'detail': self.status_label + ' reports the server ' + health['state'] + '.'}
            return {**result, 'state': 'unsupported', 'step': health['state'],
                    'detail': self.status_label + ' reports ' + health['state'] + '; no automated reconnect procedure exists for this server.'}
        except ConnectionDoctorError as error:
            return {**result, 'state': error.state, 'step': error.step, 'detail': str(error)}

    def _console_consent(self, authorize_url):
        return self.chrome(console_consent_prompt(authorize_url, self.settings.owner_email))

    def _reconnect(self, result, attempt):
        """Policy gates, audit start/end, then the attempt; every exit records an outcome without secrets."""
        result = {**result, 'action': 'reconnect'}
        if not self.settings.reconnect_enabled:
            return {**result, 'state': 'disabled', 'detail': 'Automatic reconnects are turned off by the owner.'}
        audit = NativeAudit(self.private_dir, clock=self.clock)
        record = {'event': 'connection_reconnect', 'connection': result['name'], 'kind': result['kind']}
        try:
            allowed, retry_after = self.policy.reserve(result['name'])
            if not allowed:
                audit.append({**record, 'phase': 'refused', 'outcome': 'rate_limited', 'retry_after_seconds': retry_after})
                return {**result, 'state': 'rate_limited', 'step': 'policy',
                        'detail': 'Reconnect limit reached; next attempt allowed in ' + str(retry_after) + ' seconds.'}
            audit.append({**record, 'phase': 'start'})
        except (NativeAuditError, OSError):
            return {**result, 'state': 'failed', 'step': 'audit', 'detail': 'The audit is unavailable, so the reconnect was held.'}
        started = time.monotonic()
        try:
            attempt()
            outcome = {**result, 'state': 'reconnected', 'detail': 'Reconnected and verified.'}
        except ConnectionDoctorError as error:
            outcome = {**result, 'state': error.state, 'step': error.step, 'detail': str(error)}
        try:
            audit.append({**record, 'phase': 'end', 'outcome': outcome['state'], 'step': outcome['step'] or 'none',
                          'duration_ms': int((time.monotonic() - started) * 1000)})
        except (NativeAuditError, OSError):
            outcome['audit'] = 'unrecorded'
        return outcome


# ---------------------------------------------------------------- native wiring hooks


def configured_connections(config):
    """Every connection the doctor manages for this configuration: its OAuth servers, then the AWS (CloudWatch) server."""
    try:
        settings = ConnectionSettings.from_config(config)
    except ConnectionDoctorError:
        return [DEFAULT_AWS_SERVER]   # The doctor itself reports the configuration error per name.
    return list(dict.fromkeys([*settings.oauth_servers, settings.aws_server]))


def required_codex_connections(config, *, needed_accounts=()):
    """Map validated contextual intent (organization.accounts kinds) to their configured connections, without reading message text."""
    profile = org_profile.active()
    if not org_profile.valid_account_selection(needed_accounts, profile):
        raise ConnectionDoctorError('configuration','The required account selection is invalid.')
    if not needed_accounts:return []
    try:
        settings = ConnectionSettings.from_config(config)
    except ConnectionDoctorError:
        return []
    configured = {*settings.oauth_servers, settings.aws_server}
    return list(dict.fromkeys(account.connection for account in profile.accounts
                              if account.kind in needed_accounts and account.connection in configured))


def ensure_connections(config, needs, *, private_dir, **dependencies):
    """Native wiring hook: check and, where authorized, reconnect ``needs`` (MCP server names). Returns the doctor report."""
    try:
        settings = ConnectionSettings.from_config(config, home=dependencies.get('home'))
        return ConnectionDoctor(settings, private_dir, **dependencies).ensure(needs)
    except ConnectionDoctorError as error:
        return {'ok': False, 'connections': [{'name': name, 'kind': 'status', 'state': error.state, 'action': 'checked',
                                              'step': error.step, 'detail': str(error)} for name in dict.fromkeys(needs)]}


def ensure_codex_connections(config, needs, *, private_dir, admission=None, **dependencies):
    """Parent-only Codex preflight. Never starts Claude for browser or status checks."""
    try:
        settings = ConnectionSettings.from_config(config, home=dependencies.get('home'))
        from .work_auth import WorkSessionConsent, AwsSessionConsent
        def denied_admission():
            raise ConnectionDoctorError('native_admission', 'A current authorized native task is required before consent.')
        def no_legacy_chrome(_prompt):
            raise ConnectionDoctorError('consent_browser', 'The legacy browser procedure is unavailable in Codex.')
        current_admission = admission or denied_admission
        parent_transport = dependencies.get('transport') or graph.default_transport
        def admitted_transport(method, url, **options):
            # Registration, refresh, code exchange and protected MCP POSTs are
            # parent account operations; recheck immediately at the actual sink.
            if method.upper() not in ('GET', 'HEAD'):
                current_admission()
            return parent_transport(method, url, **options)
        dependencies['transport'] = admitted_transport
        if dependencies.get('chrome') is None:
            dependencies['chrome'] = no_legacy_chrome
        if dependencies.get('status') is None:
            dependencies['status'] = lambda: {}  # No CLI execution or invented health from config presence.
        if dependencies.get('consent_driver') is None:
            dependencies['consent_driver'] = WorkSessionConsent(settings.owner_email, admission=current_admission)
        if 'aws_approval' not in dependencies:
            def approve_aws(url, code):
                profile=settings.aws_profile or (mcp_server_definition(settings.aws_server,settings.workspace,
                    home=dependencies.get('home')) or {}).get('aws_profile')
                config_file=Path(dependencies['home'])/'.aws'/'config' if dependencies.get('home') is not None else None
                return AwsSessionConsent(profile,settings.owner_email,admission=current_admission,
                                         config_file=config_file).authorize(url,code)
            dependencies['aws_approval'] = approve_aws
        dependencies['status_label'] = 'Parent connection check'
        dependencies['verify_oauth'] = True
        return ConnectionDoctor(settings, private_dir, **dependencies).ensure(needs)
    except ConnectionDoctorError as error:
        return {'ok': False, 'connections': [{'name': name, 'kind': 'status', 'state': error.state, 'action': 'checked',
                                              'step': error.step, 'detail': str(error)} for name in dict.fromkeys(needs)]}


def native_mcp_overrides(private_dir, config=None, *, min_lifetime=OVERRIDE_MIN_LIFETIME_SECONDS, **dependencies):
    """Native wiring hook: ``{'mcp_config': {...}, 'env': {...}, 'servers': [...]}`` for bot-owned OAuth servers with a usable token.

    Write ``mcp_config`` to a private file for ``--mcp-config`` and merge ``env`` into the child environment only;
    the env values are bearer tokens and must never be logged. Servers without a usable token are omitted, so the
    owner's own registration of the same name stays in effect. Access tokens may be short-lived (15 minutes on some servers),
    so ``min_lifetime`` refreshes early; a run longer than the token sees 401s and needs a new override.
    """
    settings = ConnectionSettings.from_config(config or {}, home=dependencies.get('home'))
    doctor = ConnectionDoctor(settings, private_dir, **dependencies)
    servers, environment = {}, {}
    for name in settings.oauth_servers:
        try:
            connection = doctor.oauth_connection(name)
            token = connection.access_token(min_lifetime=min_lifetime)
        except ConnectionDoctorError:
            continue
        variable = token_environment_name(name)
        servers[name] = {'type': 'http', 'url': connection.resource, 'headers': {'Authorization': 'Bearer ${' + variable + '}'}}
        environment[variable] = token
    return {'mcp_config': {'mcpServers': servers}, 'env': environment, 'servers': sorted(servers)}


# ---------------------------------------------------------------- command line


def main(argv=None):
    """``discover <resource-url>`` prints metadata keys; ``aws-check <profile>`` prints ok/expired/error. Read-only."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) == 2 and arguments[0] == 'discover':
        try:
            print(json.dumps(discover(arguments[1]).summary(), indent=2))
        except ConnectionDoctorError as error:
            print(json.dumps({'step': error.step, 'state': error.state, 'detail': str(error)}))
            return 1
        return 0
    if len(arguments) == 2 and arguments[0] == 'aws-check':
        print(AwsSsoConnection(arguments[1]).state())
        return 0
    print('usage: python -m teams_assistant.connections discover <resource-url> | aws-check <profile>', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
