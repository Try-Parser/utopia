import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import connections, graph
from teams_assistant.native_audit import AUDIT_NAME

OWNER = 'owner@example.test'  # ai-department-allow: email


class Adapter:
    def protect(self, data):
        return b'fixture-only:' + base64.b64encode(data)

    def unprotect(self, data):
        if not data.startswith(b'fixture-only:'):
            raise ValueError('invalid fixture')
        return base64.b64decode(data.removeprefix(b'fixture-only:'))


class FakeAuthorizationServer:
    """RFC 9728/8414/7591 + PKCE S256 authorization-code server with rotating refresh tokens."""

    def __init__(self, *, pkce=True, registration=True, issuer_parameter=True):
        self.pkce, self.registration, self.issuer_parameter = pkce, registration, issuer_parameter
        self.clients, self.codes, self.refresh_tokens, self.access_tokens = {}, {}, {}, set()
        self.token_requests, self.registrations, self.counter = [], 0, 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def _json(self, status, value, headers=()):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                for key, item in headers:
                    self.send_header(key, item)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                server.get(self)

            def do_POST(self):
                server.post(self)

        self.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base = 'http://127.0.0.1:' + str(self.http.server_port)
        self.resource = self.base + '/workspace/mcp'
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()

    def _token(self, prefix):
        self.counter += 1
        return prefix + '-' + str(self.counter) + '-' + os.urandom(8).hex()

    def get(self, handler):
        parsed = urllib.parse.urlsplit(handler.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.path == '/workspace/mcp':
            return handler._json(401, {'error': 'invalid_token'}, [('WWW-Authenticate', 'Bearer resource_metadata="' + self.base
                                                                    + '/.well-known/oauth-protected-resource/workspace/mcp"')])
        if parsed.path == '/.well-known/oauth-protected-resource/workspace/mcp':
            return handler._json(200, {'resource': self.resource, 'authorization_servers': [self.base],
                                       'scopes_supported': ['mcp:access', 'mcp:write']})
        if parsed.path == '/.well-known/oauth-authorization-server':
            return handler._json(200, {
                'issuer': self.base, 'authorization_endpoint': self.base + '/oauth2/authorize', 'token_endpoint': self.base + '/oauth2/token',
                **({'registration_endpoint': self.base + '/register'} if self.registration else {}),
                'response_types_supported': ['code'], 'grant_types_supported': ['authorization_code', 'refresh_token'],
                'code_challenge_methods_supported': ['S256'] if self.pkce else [], 'token_endpoint_auth_methods_supported': ['none'],
                'authorization_response_iss_parameter_supported': self.issuer_parameter})
        if parsed.path == '/oauth2/authorize':
            client = self.clients.get(query.get('client_id'))
            redirect = urllib.parse.urlsplit(query.get('redirect_uri', ''))
            registered = urllib.parse.urlsplit(client['redirect_uris'][0]) if client else None
            # Loopback IP redirects match on everything except the port (RFC 8252 §7.3).
            if (not client or redirect.hostname != '127.0.0.1' or (redirect.scheme, redirect.path) != (registered.scheme, registered.path)
                    or query.get('code_challenge_method') != 'S256' or query.get('resource') != self.resource):
                return handler._json(400, {'error': 'invalid_request'})
            code = self._token('code')
            self.codes[code] = {'client_id': query['client_id'], 'redirect_uri': query['redirect_uri'], 'challenge': query['code_challenge']}
            location = query['redirect_uri'] + '?' + urllib.parse.urlencode({'code': code, 'state': query['state'], 'iss': self.base})
            handler.send_response(302)
            handler.send_header('Location', location)
            handler.end_headers()
            return None
        return handler._json(404, {'error': 'not_found'})

    def post(self, handler):
        length = int(handler.headers.get('Content-Length', 0))
        raw = handler.rfile.read(length)
        if handler.path == '/register':
            self.registrations += 1
            request = json.loads(raw)
            client_id = 'client-' + str(self.registrations)
            self.clients[client_id] = request
            return handler._json(201, {'client_id': client_id, **request})
        if handler.path == '/workspace/mcp':
            authorization = handler.headers.get('Authorization', '')
            return handler._json(200 if authorization.removeprefix('Bearer ') in self.access_tokens else 401, {})
        if handler.path != '/oauth2/token':
            return handler._json(404, {})
        form = dict(urllib.parse.parse_qsl(raw.decode()))
        self.token_requests.append(form)
        if form.get('resource') != self.resource:
            return handler._json(400, {'error': 'invalid_target'})
        if form.get('grant_type') == 'authorization_code':
            grant = self.codes.pop(form.get('code'), None)
            expected = base64.urlsafe_b64encode(hashlib.sha256(form.get('code_verifier', '').encode()).digest()).rstrip(b'=').decode()
            if not grant or grant['redirect_uri'] != form.get('redirect_uri') or grant['client_id'] != form.get('client_id') \
                    or grant['challenge'] != expected:
                return handler._json(400, {'error': 'invalid_grant'})
        elif form.get('grant_type') == 'refresh_token':
            if self.refresh_tokens.pop(form.get('refresh_token'), None) != form.get('client_id'):
                return handler._json(400, {'error': 'invalid_grant'})
        else:
            return handler._json(400, {'error': 'unsupported_grant_type'})
        access, refresh = self._token('access'), self._token('refresh')
        self.access_tokens.add(access)
        self.refresh_tokens[refresh] = form['client_id']
        return handler._json(200, {'access_token': access, 'refresh_token': refresh, 'token_type': 'Bearer', 'expires_in': 900,
                                   'scope': 'mcp:access'})


def browser_consent(url):
    """Stands in for the Chrome child: follow the authorize redirect to the loopback receiver."""
    with urllib.request.urlopen(url, timeout=10) as response:
        response.read()
    return 'approved'


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class OAuthFlowTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeAuthorizationServer()
        self.addCleanup(self.server.close)
        self.directory = Path(tempfile.mkdtemp())
        self.clock = Clock()

    def connection(self, **options):
        return connections.OAuthConnection('example-mcp', self.server.resource, self.directory, vault_adapter=Adapter(),
                                           clock=self.clock, **options)

    def test_discovery_reads_challenge_resource_and_authorization_metadata(self):
        metadata = connections.discover(self.server.resource)
        self.assertEqual((metadata.issuer, metadata.token_endpoint), (self.server.base, self.server.base + '/oauth2/token'))
        self.assertEqual(metadata.scopes, ('mcp:access', 'mcp:write'))
        self.assertIsNone(metadata.unsupported_step())
        self.assertEqual(set(metadata.summary()) >= {'issuer', 'registration_endpoint', 'code_challenge_methods_supported'}, True)

    def test_unsupported_flows_name_the_exact_step(self):
        self.server.pkce = False
        self.assertIn('PKCE S256', connections.discover(self.server.resource).unsupported_step())
        self.server.pkce, self.server.registration = True, False
        metadata = connections.discover(self.server.resource)
        self.assertIn('Dynamic client registration', metadata.unsupported_step())
        self.assertIsNone(metadata.unsupported_step(has_client_id=True))
        with self.assertRaises(connections.ConnectionDoctorError) as raised:
            self.connection().connect(browser_consent)
        self.assertEqual((raised.exception.state, raised.exception.step), ('unsupported', 'discovery'))

    def test_full_flow_registers_once_exchanges_with_pkce_verifies_and_refreshes_with_rotation(self):
        connection = self.connection()
        status = connection.connect(browser_consent)
        self.assertEqual((status['signed_in'], status['refreshable'], status['expires_in']), (True, True, 900))
        exchange = self.server.token_requests[-1]
        self.assertEqual((exchange['grant_type'], exchange['resource']), ('authorization_code', self.server.resource))
        self.assertTrue(exchange['redirect_uri'].startswith('http://127.0.0.1:'))
        first = connection.access_token()
        self.assertIn(first, self.server.access_tokens)
        self.clock.now += 900
        second = connection.access_token()
        self.assertNotEqual(first, second)
        self.assertEqual(self.server.token_requests[-1]['grant_type'], 'refresh_token')
        connection.connect(browser_consent)  # A later reconnect reuses the registered client.
        self.assertEqual(self.server.registrations, 1)

    def test_revoked_refresh_token_requires_reconnect_and_keeps_the_client(self):
        connection = self.connection()
        connection.connect(browser_consent)
        self.server.refresh_tokens.clear()
        self.clock.now += 900
        with self.assertRaises(connections.ReconnectRequired):
            connection.access_token()
        self.assertEqual(connection.status()['signed_in'], False)
        self.assertEqual(connection.status()['registered'], True)

    def test_vault_round_trip_is_encrypted_at_rest(self):
        connection = self.connection()
        connection.connect(browser_consent)
        raw = connection.vault.path.read_bytes()
        token = connection.access_token()
        self.assertNotIn(token.encode(), raw)
        self.assertTrue(raw.startswith(b'fixture-only:'))
        self.assertEqual(connection.vault.load()['access_token'], token)

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI only')
    def test_real_dpapi_vault_round_trip(self):
        vault = graph.TokenVault(self.directory / 'dpapi.vault')
        vault.save({'access_token': 'value-for-test'})
        self.assertNotIn(b'value-for-test', vault.path.read_bytes())
        self.assertEqual(vault.load(), {'access_token': 'value-for-test'})

    def test_overrides_put_the_token_in_env_and_reference_it_from_the_mcp_config(self):
        config = {'connections': {'oauth_servers': {'example-mcp': {'url': self.server.resource}}}}
        empty = connections.native_mcp_overrides(self.directory, config, vault_adapter=Adapter(), clock=self.clock)
        self.assertEqual(empty, {'mcp_config': {'mcpServers': {}}, 'env': {}, 'servers': []})
        self.connection().connect(browser_consent)
        overrides = connections.native_mcp_overrides(self.directory, config, vault_adapter=Adapter(), clock=self.clock, min_lifetime=60)
        server = overrides['mcp_config']['mcpServers']['example-mcp']
        self.assertEqual(server, {'type': 'http', 'url': self.server.resource,
                                  'headers': {'Authorization': 'Bearer ${UTOPIA_MCP_TOKEN_EXAMPLE_MCP}'}})
        self.assertIn(overrides['env']['UTOPIA_MCP_TOKEN_EXAMPLE_MCP'], self.server.access_tokens)
        self.assertNotIn(overrides['env']['UTOPIA_MCP_TOKEN_EXAMPLE_MCP'], json.dumps(overrides['mcp_config']))
        self.assertEqual(connections.token_environment_name('web-api1'), 'UTOPIA_MCP_TOKEN_WEB_API1')


class LoopbackTests(unittest.TestCase):
    def call(self, url):
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    def test_state_mismatch_is_rejected_and_the_genuine_callback_still_completes(self):
        with connections.LoopbackReceiver('expected-state', 'https://issuer.example', require_issuer=True) as receiver:
            base = receiver.redirect_uri
            self.assertEqual(self.call(base + '?code=stolen&state=wrong&iss=https://issuer.example'), 400)
            self.assertEqual(self.call(base + '?code=stolen&state=expected-state&iss=https://evil.example'), 400)
            self.assertEqual(self.call(base + '?code=stolen&state=expected-state'), 400)
            self.assertEqual(self.call(base.replace('/callback', '/other') + '?code=x&state=expected-state'), 404)
            self.assertEqual(self.call(base + '?code=genuine&state=expected-state&iss=https://issuer.example'), 200)
            self.assertEqual(receiver.wait(5), 'genuine')

    def test_only_mismatched_callbacks_time_out_with_that_reason(self):
        with connections.LoopbackReceiver('expected-state', 'https://issuer.example') as receiver:
            self.call(receiver.redirect_uri + '?code=stolen&state=wrong')
            with self.assertRaises(connections.ConnectionDoctorError) as raised:
                receiver.wait(0.5)
        self.assertIn('mismatched state', str(raised.exception))

    def test_authorization_error_is_reported_as_needing_the_owner(self):
        with connections.LoopbackReceiver('s', 'https://issuer.example') as receiver:
            self.call(receiver.redirect_uri + '?error=access_denied&state=s')
            with self.assertRaises(connections.ConnectionDoctorError) as raised:
                receiver.wait(5)
        self.assertEqual(raised.exception.state, 'needs_owner')


FAKE_AWS = textwrap.dedent('''
    import pathlib, sys, time
    marker = pathlib.Path(__file__).with_name('approved')
    arguments = sys.argv[1:]
    if arguments[:2] == ['sts', 'get-caller-identity']:
        if marker.exists():
            print('{"Account": "000000000000"}'); sys.exit(0)
        print('Error when retrieving token from sso: Token has expired and refresh failed', file=sys.stderr); sys.exit(255)
    if arguments[:2] == ['sso', 'login']:
        print('Browser will not be automatically opened.')
        print('Please visit the following URL:')
        print('')
        print('https://oidc.us-east-2.amazonaws.com/authorize?response_type=code&client_id=fixture&state=fixture', flush=True)
        deadline = time.time() + 20
        while time.time() < deadline and not marker.exists():
            time.sleep(0.05)
        sys.exit(0 if marker.exists() else 1)
    sys.exit(2)
''')


class AwsSsoTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        script = self.directory / 'aws.py'
        script.write_text(FAKE_AWS, encoding='utf-8')
        self.command = (sys.executable, str(script))

    def test_expired_session_is_detected_and_reconnected_through_the_browser_procedure(self):
        connection = connections.AwsSsoConnection('dev_profile', command=self.command)
        self.assertEqual(connection.state(), 'expired')
        seen = {}

        def approve(url, code):
            seen['url'] = url
            (self.directory / 'approved').write_text('yes')
            return 'approved'

        self.assertEqual(connection.reconnect(approve), 'ok')
        self.assertTrue(seen['url'].startswith('https://oidc.us-east-2.amazonaws.com/authorize?'))
        self.assertEqual(connection.state(), 'ok')

    def test_mfa_verdict_is_reported_as_needing_the_owner(self):
        connection = connections.AwsSsoConnection('dev_profile', command=self.command)
        with self.assertRaises(connections.ConnectionDoctorError) as raised:
            connection.reconnect(lambda url, code: 'mfa_required')
        self.assertEqual((raised.exception.state, raised.exception.step), ('needs_owner', 'sso_approval'))

    def test_invalid_profile_names_are_refused(self):
        with self.assertRaises(connections.ConnectionDoctorError):
            connections.AwsSsoConnection('dev profile; rm -rf', command=self.command)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeAuthorizationServer()
        self.addCleanup(self.server.close)
        self.directory = Path(tempfile.mkdtemp())
        self.clock = Clock()
        self.prompts = []

    def chrome(self, prompt):
        self.prompts.append(prompt)
        return browser_consent(prompt.split('authorization address:\n', 1)[1].split('\n', 1)[0])

    def ensure(self, needs, **section):
        config = {'connections': {'owner_email': OWNER, 'oauth_servers': {'example-mcp': {'url': self.server.resource}}, **section}}
        return connections.ensure_connections(config, needs, private_dir=self.directory, vault_adapter=Adapter(), chrome=self.chrome,
                                              clock=self.clock, status=lambda: {'figma': {'state': 'connected'},
                                                                                 'datadog': {'state': 'needs_auth'}})

    def audit_text(self):
        return (self.directory / AUDIT_NAME).read_text(encoding='utf-8')

    def test_reconnects_then_reports_ok_and_audits_without_secrets(self):
        report = self.ensure(['example-mcp', 'figma', 'datadog'])
        states = {item['name']: item['state'] for item in report['connections']}
        self.assertEqual(states, {'example-mcp': 'reconnected', 'figma': 'ok', 'datadog': 'unsupported'})
        self.assertIn(OWNER, self.prompts[0])
        self.assertIn('ticking any that are unticked', self.prompts[0])
        authorize_url = self.prompts[0].split('authorization address:\n', 1)[1].split('\n', 1)[0]
        authorize = urllib.parse.parse_qs(urllib.parse.urlsplit(authorize_url).query)
        self.assertEqual(authorize['scope'], ['mcp:access mcp:write'])
        self.assertEqual(self.server.clients['client-1']['scope'], 'mcp:access mcp:write')
        self.assertIn('close every tab you opened', self.prompts[0])
        self.assertEqual(self.ensure(['example-mcp'])['connections'][0]['state'], 'ok')
        audit = self.audit_text()
        records = [json.loads(line) for line in audit.splitlines()]
        self.assertEqual([(item['event'], item['phase']) for item in records],
                         [('connection_reconnect', 'start'), ('connection_reconnect', 'end')])
        self.assertEqual(records[-1]['outcome'], 'reconnected')
        secrets = [*self.server.access_tokens, *self.server.refresh_tokens, *(form.get('code', '') for form in self.server.token_requests)]
        self.assertTrue(secrets)
        for secret in filter(None, secrets):
            self.assertNotIn(secret, audit)
        self.assertNotIn('code_challenge', audit)
        self.assertNotIn(OWNER, audit)

    def test_rate_limit_holds_further_attempts_and_is_audited(self):
        failing = lambda prompt: 'otp_unavailable'
        self.chrome = failing
        results = [self.ensure(['example-mcp'], reconnects_per_hour=2)['connections'][0] for _ in range(3)]
        self.assertEqual([item['state'] for item in results], ['needs_owner', 'needs_owner', 'rate_limited'])
        self.assertIn('Outlook', results[0]['detail'])
        self.assertIn('rate_limited', self.audit_text())
        self.clock.now += 3601
        self.assertEqual(self.ensure(['example-mcp'], reconnects_per_hour=2)['connections'][0]['state'], 'needs_owner')

    def test_disabled_reconnect_and_missing_owner_email_never_attempt(self):
        self.assertEqual(self.ensure(['example-mcp'], reconnect=False)['connections'][0]['state'], 'disabled')
        report = connections.ensure_connections({'connections': {'oauth_servers': {'example-mcp': {'url': self.server.resource}}}},
                                                ['example-mcp'], private_dir=self.directory, vault_adapter=Adapter(),
                                                chrome=self.chrome, clock=self.clock)
        self.assertEqual((report['ok'], report['connections'][0]['state']), (False, 'needs_owner'))
        self.assertEqual(self.prompts, [])
        self.assertFalse((self.directory / AUDIT_NAME).exists())

    def test_invalid_settings_fail_closed(self):
        report = connections.ensure_connections({'connections': {'unknown': 1}}, ['cloudwatch'], private_dir=self.directory)
        self.assertEqual((report['ok'], report['connections'][0]['step']), (False, 'configuration'))

    def test_aws_profile_comes_from_the_cloudwatch_server_definition(self):
        home = self.directory / 'home'
        home.mkdir()
        workspace = self.directory / 'workspace'
        (home / '.claude.json').write_text(json.dumps({'projects': {str(workspace): {'mcpServers': {'cloudwatch': {
            'command': 'cloudwatch-mcp', 'env': {'AWS_PROFILE': 'fixture_profile', 'AWS_SECRET_ACCESS_KEY': 'never-read'}}}}}}))
        definition = connections.mcp_server_definition('cloudwatch', workspace, home=home)
        self.assertEqual(definition, {'type': 'stdio', 'url': None, 'aws_profile': 'fixture_profile'})
        calls = []

        class Result:
            returncode, stderr = 0, ''

        report = connections.ensure_connections({'connections': {'workspace': str(workspace)}}, ['cloudwatch'], private_dir=self.directory,
                                                home=home, aws_runner=lambda arguments: calls.append(arguments) or Result())
        self.assertEqual(report['connections'][0]['state'], 'ok')
        self.assertIn('fixture_profile', calls[0])


class StatusTests(unittest.TestCase):
    SAMPLE = textwrap.dedent('''\
        Checking MCP server health…

        [mcp-sdk] SEP-2352: stored OAuth credential has no 'issuer' stamp. ensure your provider round-trips the issuer field.
        claude.ai Gmail: https://gmailmcp.googleapis.com/mcp/v1 - ✔ Connected
        claude.ai Slack: https://mcp.slack.com/mcp - ! Needs authentication
        datadog: https://mcp.datadoghq.com/v1/mcp (HTTP) - ✔ Connected
        example-mcp: https://web.example.test/workspace/mcp?debug=1 (HTTP) - ! Needs authentication
        web-copilot: node server.js --token=fixture-secret - ✔ Connected
        ms365: npx -y server - ✘ Failed to connect — MCP server "ms365" connection timed out with detail fixture-secret
        ''')

    def test_parse_reports_state_transport_and_host_only(self):
        servers = connections.parse_mcp_list(self.SAMPLE)
        self.assertEqual(servers['example-mcp'], {'state': 'needs_auth', 'transport': 'http', 'host': 'web.example.test'})
        self.assertEqual(servers['claude.ai Slack']['state'], 'needs_auth')
        self.assertEqual(servers['ms365']['state'], 'failed')
        self.assertEqual(servers['web-copilot'], {'state': 'connected', 'transport': 'stdio', 'host': None})
        self.assertNotIn('fixture-secret', json.dumps(servers))
        self.assertEqual(len(servers), 6)

    def test_status_is_cached_per_directory_for_sixty_seconds(self):
        calls, clock = [], Clock(100.0)
        runner = lambda arguments, cwd: calls.append((arguments, cwd)) or self.SAMPLE
        directory = tempfile.mkdtemp()
        first = connections.mcp_status(directory, runner=runner, clock=clock)
        clock.now += 30
        connections.mcp_status(directory, runner=runner, clock=clock)
        clock.now += 31
        connections.mcp_status(directory, runner=runner, clock=clock)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], ['claude', 'mcp', 'list'])
        self.assertEqual(first['datadog']['state'], 'connected')

    def test_chrome_child_gets_the_prompt_on_stdin_and_only_its_verdict_is_kept(self):
        script = Path(tempfile.mkdtemp()) / 'claude.py'
        script.write_text(textwrap.dedent('''
            import sys
            prompt = sys.stdin.read()
            ok = '--chrome' in sys.argv and 'mcp__claude-in-chrome__*' in sys.argv and 'open this' in prompt
            print('transcript with a fixture-secret line')
            print('RESULT: ' + ('approved' if ok else 'page_error'))
        '''), encoding='utf-8')
        verdict = connections.run_chrome_procedure('please open this', command=(sys.executable, str(script)), timeout=30,
                                                   environment=dict(os.environ))
        self.assertEqual(verdict, 'approved')

    def test_chrome_verdict_accepts_only_known_last_result(self):
        self.assertEqual(connections.chrome_verdict('work\nRESULT: approved\n'), 'approved')
        self.assertEqual(connections.chrome_verdict('RESULT: approved\nRESULT: mfa_required'), 'mfa_required')
        self.assertEqual(connections.chrome_verdict('RESULT: something_else'), 'no_verdict')
        self.assertEqual(connections.chrome_verdict(''), 'no_verdict')


if __name__ == '__main__':
    unittest.main()
