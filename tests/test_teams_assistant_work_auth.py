"""Parent-only consent with synthetic browser and real local PKCE loopback fixtures."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import connections, work_auth

OWNER = 'owner@example.test'  # ai-department-allow: email
CALLBACK = 'http://127.0.0.1:32123/callback'


def request():
    return work_auth.ConsentRequest('https://api.example.test/oauth2/authorize',  # ai-department-allow: internal-host
        'https://api.example.test', 'registered-client', CALLBACK, 's' * 43,  # ai-department-allow: internal-host
        'https://api.example.test/workspace/mcp', ('mcp:access', 'mcp:write'), 'c' * 43)  # ai-department-allow: internal-host


def authorize_url(value):
    return value.authorization_endpoint + '?' + urlencode({'response_type': 'code', 'client_id': value.client_id,
        'redirect_uri': value.callback_uri, 'state': value.state, 'resource': value.resource, 'scope': ' '.join(value.scopes),
        'code_challenge_method': 'S256', 'code_challenge': value.code_challenge})


def content(text):
    return {'content': [{'type': 'text', 'text': text}]}


class ConsentChrome:
    def __init__(self, context=None):
        self.context = context or request()
        self.pages = {0: 'https://owner-private.invalid/mail'}
        self.checked = [True, False]
        self.owner = OWNER
        self.stopped = False
        self.calls = []
        self.sign_in = False
        self.bad_state = False
        self.extra_scope = False
        self.fail_cleanup = False

    def __enter__(self): return self

    def __exit__(self, *_): self.stopped = True

    def listing(self):
        return content('\n'.join(str(k) + ': ' + v for k, v in self.pages.items()))

    def tool(self, name, args, **_):
        self.calls.append((name, dict(args)))
        if name == 'list_pages': return self.listing()
        if name == 'new_page':
            self.pages[4] = args['url']; return self.listing()
        if name == 'navigate_page':
            self.pages[4] = 'https://api.example.test/oauth/mcp/' + ('login' if self.sign_in else 'consent') + '?' + urlencode({  # ai-department-allow: internal-host
                'client_id': self.context.client_id, 'scope': ' '.join(self.context.scopes), 'state': 'server-consent-nonce'})
            return self.listing()
        if name == 'take_snapshot':
            if self.pages[4].startswith(CALLBACK): return content('uid=1_0 RootWebArea "Connection received. You can close this tab."')
            if self.sign_in: return content('uid=1_0 RootWebArea "Sign in"\nuid=1_1 textbox "Work email"')
            lines = ['uid=1_0 RootWebArea "Allow ' + connections.CLIENT_NAME + ' to use Console"',
                     'uid=1_1 StaticText "' + self.owner + '"']
            for index, scope in enumerate(self.context.scopes):
                lines.append('uid=1_' + str(index + 2) + ' checkbox "' + work_auth.scope_labels()[scope] + '"' + (' checked' if self.checked[index] else ''))
            if self.extra_scope: lines.append('uid=1_8 checkbox "Unrequested scope"')
            lines.append('uid=1_9 button "Allow 2 of 2"')
            return content('\n'.join(lines))
        if name == 'click':
            if args['uid'] == '1_3': self.checked[1] = True
            elif args['uid'] == '1_9':
                self.pages[4] = CALLBACK + '?' + urlencode({'code': 'PRIVATE_AUTH_CODE_CANARY',
                    'state': 'wrong-state' if self.bad_state else self.context.state, 'iss': self.context.issuer})
            else: raise AssertionError('Unexpected control')
            return self.listing()
        if name == 'close_page':
            if not self.fail_cleanup: self.pages.pop(args['pageId'], None)
            return self.listing()
        raise AssertionError('Unexposed operation')


class ConsentTests(unittest.TestCase):
    def setUp(self):
        self.context = request()
        self.chrome = ConsentChrome(self.context)
        self.admissions = []

    def driver(self, admission=None):
        return work_auth.WorkSessionConsent(OWNER, admission=admission or (lambda: self.admissions.append(True)),
                                           transport=lambda: self.chrome)

    def test_contract_checksum_and_executable_binding_vectors(self):
        raw = (ROOT / 'apps/teams-assistant/work-auth.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '2f050b11a44b556c47fa1654d8eb1a3a55eb39695f3bf5c94a9848700bd4e8c6')
        for case in json.loads(raw)['golden']:
            with self.subTest(case=case['id']):
                url = authorize_url(self.context)
                if case['mutation'] == 'host': url = url.replace('api.example.test', 'outside.invalid', 1)  # ai-department-allow: internal-host
                elif case['mutation'] != 'none':
                    parts = urlsplit(url); values = parse_qs(parts.query); values[case['mutation']] = ['wrong-value']
                    url = self.context.authorization_endpoint + '?' + urlencode(values, doseq=True)
                if case['allowed']: self.context.validate(url)
                else:
                    with self.assertRaises(connections.ConnectionDoctorError): self.context.validate(url)

    def test_existing_session_exact_account_scope_and_callback_uses_only_own_controls(self):
        self.assertEqual(self.driver().authorize(authorize_url(self.context), self.context), 'approved')
        self.assertEqual([args['uid'] for name, args in self.chrome.calls if name == 'click'], ['1_3', '1_9'])
        self.assertEqual(self.chrome.pages, {0: 'https://owner-private.invalid/mail'})
        self.assertTrue(self.chrome.stopped)
        self.assertGreater(len(self.admissions), 4)
        self.assertFalse(any(name in ('fill', 'evaluate_script', 'get_cookies', 'select_page') for name, _ in self.chrome.calls))

    def test_scope_switch_names_accept_only_actual_fixed_template_badges(self):
        self.assertEqual(work_auth._scope_for_label('Change workspace flows Live Allowed before'), 'mcp:write')
        self.assertEqual(work_auth._scope_for_label('Manage tools and knowledge Live Audited Off by default'), 'mcp:tooling')
        self.assertIsNone(work_auth._scope_for_label('Change workspace flows Trust a different application'))

    def test_wrong_account_unknown_scope_callback_state_or_disabled_admission_refuses_and_cleans(self):
        for mutation in ('account', 'scopes', 'callback', 'admission'):
            with self.subTest(mutation=mutation):
                self.chrome = ConsentChrome(self.context)
                if mutation == 'account': self.chrome.owner = 'other@example.test'  # ai-department-allow: email
                if mutation == 'scopes': self.chrome.extra_scope = True
                if mutation == 'callback': self.chrome.bad_state = True
                def admit():
                    if mutation == 'admission' and any(name == 'new_page' for name, _ in self.chrome.calls):
                        raise ValueError('Held task')
                with self.assertRaises(connections.ConnectionDoctorError) as failure:
                    self.driver(admission=admit).authorize(authorize_url(self.context), self.context)
                self.assertNotIn('PRIVATE_AUTH_CODE_CANARY', str(failure.exception))
                self.assertNotIn(self.context.state, str(failure.exception))
                self.assertEqual(set(self.chrome.pages), {0})
                self.assertTrue(self.chrome.stopped)
                if mutation in ('account', 'scopes', 'admission'):
                    self.assertFalse(any(name == 'click' for name, _ in self.chrome.calls))

    def test_login_never_types_email_password_or_otp_and_cleanup_failure_cannot_be_approval(self):
        self.chrome.sign_in = True
        self.assertEqual(self.driver().authorize(authorize_url(self.context), self.context), 'credentials_requested')
        self.assertFalse(any(name in ('fill', 'click') for name, _ in self.chrome.calls))
        self.chrome = ConsentChrome(self.context); self.chrome.fail_cleanup = True
        with self.assertRaises(connections.ConnectionDoctorError) as failure:
            self.driver().authorize(authorize_url(self.context), self.context)
        self.assertEqual(failure.exception.step, 'consent_cleanup')
        self.assertTrue(self.chrome.stopped)

    def test_callback_is_exact_parent_loopback_not_general_localhost_or_foreign_redirect(self):
        for value in ('http://localhost:32123/callback?state=' + self.context.state + '&code=x',
                      'http://127.0.0.1:32124/callback?state=' + self.context.state + '&code=x',
                      'http://127.0.0.1:32123/other?state=' + self.context.state + '&code=x',
                      'https://outside.invalid/?state=' + self.context.state + '&code=x'):
            with self.subTest(value=value), self.assertRaises(connections.ConnectionDoctorError): self.context.page_kind(value)

    def test_driver_shutdown_must_confirm_all_owned_targets_and_unambiguous_popup_cleanup(self):
        for update in ({'driver_cleanup_confirmed': False}, {'owned_targets_remaining': 1},
                       {'unknown_target_effect': True}):
            with self.subTest(update=update):
                self.chrome = ConsentChrome(self.context)
                self.chrome.evidence = lambda: {'driver_cleanup_confirmed': True,
                    'owned_targets_remaining': 0, 'unknown_target_effect': False, **update}
                with self.assertRaises(connections.ConnectionDoctorError) as failure:
                    self.driver().authorize(authorize_url(self.context), self.context)
                self.assertEqual(failure.exception.step, 'consent_cleanup')
                self.assertTrue(self.chrome.stopped)
                self.assertEqual(set(self.chrome.pages), {0})


class CodexDoctorTests(unittest.TestCase):
    def test_account_preflight_uses_validated_contextual_selection_without_message_regex(self):
        config = {'connections': {'oauth_servers': {'example-mcp': {}}, 'aws_server': 'cloudwatch'}}
        cases = json.loads((ROOT / 'apps/teams-assistant/work-auth.contract.json').read_text())['task_scope_vectors']
        for case in cases:
            with self.subTest(question=case['question']):
                self.assertEqual(connections.required_codex_connections(config,needed_accounts=case['needed_accounts']),case['needs'])
        self.assertEqual(connections.required_codex_connections(config),[])
        for invalid in ('web',['shell'],['web','web'],[{}],None):
            with self.subTest(invalid=invalid),self.assertRaises(connections.ConnectionDoctorError):
                connections.required_codex_connections(config,needed_accounts=invalid)

    def test_real_pkce_callback_token_exchange_and_verify_without_any_claude_status_or_browser(self):
        sys.path.insert(0, str(ROOT / 'tests'))
        import test_teams_assistant_connections as fixtures
        server = fixtures.FakeAuthorizationServer()
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as directory:
            captured = []
            class TrustedFixtureDriver:
                def authorize(self, url, context):
                    values = parse_qs(urlsplit(url).query)
                    captured.append(context)
                    assert context.state == values['state'][0]
                    assert context.callback_uri == values['redirect_uri'][0]
                    assert context.code_challenge == values['code_challenge'][0]
                    return fixtures.browser_consent(url)
            config = {'connections': {'owner_email': OWNER, 'oauth_servers': {'example-mcp': {'url': server.resource}},
                                      'aws_profile': 'fixture_profile'}}
            def aws_expired(_args): return subprocess.CompletedProcess([], 1, '', 'SSO token has expired')
            with patch.object(connections, 'run_chrome_procedure', side_effect=AssertionError('Claude browser forbidden')), \
                 patch.object(connections, 'mcp_status', side_effect=AssertionError('Claude status forbidden')):
                report = connections.ensure_codex_connections(config, ['example-mcp', 'cloudwatch', 'unknown'],
                    private_dir=Path(directory), vault_adapter=fixtures.Adapter(), consent_driver=TrustedFixtureDriver(),
                    aws_runner=aws_expired, aws_approval=False, status=None, chrome=None, admission=lambda: None)
                states = {row['name']: row['state'] for row in report['connections']}
                self.assertEqual(states, {'example-mcp': 'reconnected', 'cloudwatch': 'unsupported', 'unknown': 'unsupported'})
                fresh = connections.ensure_codex_connections(config, ['example-mcp'], private_dir=Path(directory),
                    vault_adapter=fixtures.Adapter(), consent_driver=TrustedFixtureDriver(), admission=lambda: None)
                self.assertTrue(fresh['ok'])
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0].resource, server.resource)
            self.assertTrue(server.access_tokens)
            audit = Path(directory) / 'native-audit.jsonl'
            raw = audit.read_text()
            self.assertNotIn(OWNER, raw)
            self.assertNotIn(captured[0].state, raw)
            self.assertTrue(all(token not in raw for token in server.access_tokens))

    def test_missing_current_admission_blocks_registration_before_any_browser_or_secret_effect(self):
        sys.path.insert(0, str(ROOT / 'tests'))
        import test_teams_assistant_connections as fixtures
        server = fixtures.FakeAuthorizationServer()
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as directory:
            config = {'connections': {'owner_email': OWNER, 'oauth_servers': {'example-mcp': {'url': server.resource}}}}
            report = connections.ensure_codex_connections(config, ['example-mcp'],
                private_dir=Path(directory), vault_adapter=fixtures.Adapter())
            self.assertFalse(report['ok'])
            self.assertFalse(server.clients)
            self.assertFalse(server.access_tokens)


if __name__ == '__main__': unittest.main()
