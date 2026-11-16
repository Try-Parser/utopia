"""Owned work-browser boundaries with synthetic MCP; no real account/browser/model."""
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import work_browser as module, work_browser_transport as transport
from teams_assistant.capabilities import ACTION_TOOLS, ALL_TOOLS, tools_for
from teams_assistant.native_agent import NativeAgentError, retained_browser_evidence, validate_browser_verification, write_capable, codex_mcp_identity
from teams_assistant.work_browser_policy import TOOLS, WorkBrowserError, approved_url


URL = 'https://console.example.test/console/tooling'  # ai-department-allow: internal-host
DOM = ('uid=1_0 RootWebArea "Tooling Console"\n'
       '  uid=1_1 navigation "Console"\n'
       '  uid=1_2 textbox "Search tools"\n'
       '  uid=1_3 button "Apply filter"\n'
       '  uid=1_4 row "interview_next_message Enabled"\n'
       '  uid=1_5 link "External" url="https://outside.invalid/"\n'
       '  uid=1_6 textbox "Password"\n')


def response(text):
    return {'content': [{'type': 'text', 'text': text}]}


class FakeChrome:
    def __init__(self):
        self.pages = {0: 'https://owner-private.invalid/mail'}
        self.calls = []
        self.stopped = False
        self.redirect = None
        self.fail = None
        self.leave_open = False
        self.raw = DOM

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.stopped = True

    def listing(self):
        return response('\n'.join(str(key) + ': ' + value + (' [selected]' if key != 0 else '') for key, value in self.pages.items()))

    def tool(self, name, args, **_options):
        self.calls.append((name, dict(args)))
        if name == self.fail:
            if name == 'new_page':
                self.pages[4] = args['url']  # Created, but the response was lost.
            raise WorkBrowserError('Synthetic operation timeout.')
        if name == 'list_pages': return self.listing()
        if name == 'new_page':
            self.pages[4] = args['url']; return self.listing()
        if name == 'navigate_page':
            self.pages[args['pageId']] = self.redirect or args['url']; return self.listing()
        if name == 'close_page':
            if not self.leave_open: self.pages.pop(args['pageId'], None)
            return self.listing()
        if name == 'take_snapshot': return response(self.raw)
        if name == 'wait_for' and not any(text in self.raw for text in args['text']):
            raise WorkBrowserError('Synthetic wait timeout.')
        return response('Operation completed.')


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.chrome = FakeChrome()
        self.events = []
        self.allowed = True
        self.admissions = 0
        def admit():
            self.admissions += 1
            if not self.allowed: raise WorkBrowserError('Synthetic held execution.')
        self.browser = module.WorkBrowser(admission=admit, audit=self.events.append, transport=lambda: self.chrome)
        self.addCleanup(self.browser.close)

    def open(self):
        _, data = self.browser.call('work_browser_open', {'url': URL})
        return data['tab_id']

    def test_shared_contract_inventory_and_no_readonly_allowlist_shortcut(self):
        raw = (Path(__file__).resolve().parents[1] / 'apps/teams-assistant/work-browser.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '9eed225020a5bbc4de43a0601cf6c72f6d1383eb3952f9bfcc95ca58911c74ba')
        contract = json.loads(raw)
        self.assertEqual(tuple(contract['tools']), TOOLS)
        self.assertEqual(set(module.SCHEMAS), set(TOOLS))
        # The contract's example organization is the profile the tests run under; hosts come only from it.
        profile = example_organization.PROFILE
        self.assertEqual(set(contract['approved_hosts']), set(profile.console_hosts))
        self.assertEqual(contract['approved_staging_host_pattern'], profile.staging_host_pattern().pattern)
        for vector in contract['navigation_vectors']:
            with self.subTest(url=vector['url']):
                if vector['allowed']:
                    self.assertTrue(approved_url(vector['url']))
                else:
                    with self.assertRaises(WorkBrowserError): approved_url(vector['url'])
        self.assertTrue(set(TOOLS) <= set(ACTION_TOOLS))
        self.assertFalse(set(TOOLS) & set(ALL_TOOLS))
        self.assertFalse(set(TOOLS) & set(tools_for({})))
        self.assertTrue(all(write_capable([codex_mcp_identity({'server': 'utopia_work', 'tool': name})]) for name in TOOLS))

    def test_owned_tab_actual_assertions_ui_operations_and_cleanup_leave_owner_tab_untouched(self):
        tab = self.open()
        source, observed = self.browser.call('work_browser_snapshot', {'tab_id': tab,
            'assertions': [{'text': 'interview_next_message Enabled', 'present': True}, {'text': 'Disabled', 'present': False}]})
        self.assertEqual([c['status'] for c in observed['checks']], ['passed', 'passed'])
        self.assertIn('interview_next_message', source.text)
        self.assertEqual(source.url, URL)
        self.browser.call('work_browser_fill', {'tab_id': tab, 'uid': '1_2', 'value': 'interview_next_message'})
        self.browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
        self.browser.call('work_browser_press_key', {'tab_id': tab, 'key': 'Enter'})
        self.browser.call('work_browser_wait', {'tab_id': tab, 'text': 'Enabled'})
        self.allowed = False  # A changed admission never prevents owned cleanup.
        evidence = self.browser.close()
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertTrue(self.chrome.stopped)
        self.assertEqual(self.chrome.pages, {0: 'https://owner-private.invalid/mail'})
        self.assertTrue(all(args.get('pageId') != 0 for _, args in self.chrome.calls))
        self.assertGreater(self.admissions, len(self.events) // 2)
        self.assertNotIn('interview_next_message', json.dumps(self.events))
        self.assertNotIn('owner-private', json.dumps(evidence))

    def test_url_scope_credential_material_owner_tab_and_arbitrary_arguments_refused(self):
        for value in ('http://console.example.test/', 'https://outside.invalid/', 'https://user:pw!@console.example.test/',  # ai-department-allow: internal-host
                      'https://console.example.test/?access_token=forbidden', 'file:///private', 'javascript:alert(1)',  # ai-department-allow: internal-host
                      'https://127.0.0.1/', URL + '#fragment'):
            with self.subTest(value=value), self.assertRaises(WorkBrowserError): approved_url(value)
        for name, args in [('evaluate_script', {'function': 'anything'}),
                           ('work_browser_snapshot', {'tab_id': 0}),
                           ('work_browser_open', {'url': URL, 'filePath': '/tmp/export'}),
                           ('work_browser_press_key', {'tab_id': 4, 'key': 'Control+L'})]:
            with self.subTest(name=name), self.assertRaises(WorkBrowserError): self.browser.call(name, args)
        self.assertFalse(any(name == 'take_snapshot' for name, _ in self.chrome.calls))

    def test_redirect_refused_and_only_created_tab_closed(self):
        self.chrome.redirect = 'https://outside.invalid/login'
        with self.assertRaises(WorkBrowserError): self.open()
        evidence = self.browser.close()
        self.assertFalse(evidence['uncertain'])  # A confirmed redirect is not an unknown effect.
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertEqual(set(self.chrome.pages), {0})

    def test_stage1_member_journey_host_uses_same_owned_tab_and_cleanup_boundary(self):
        _, data = self.browser.call('work_browser_open', {'url': 'https://stage1.example.test/'})  # ai-department-allow: internal-host
        source, observed = self.browser.call('work_browser_snapshot', {'tab_id': data['tab_id']})
        self.assertEqual(source.url, 'https://stage1.example.test/')  # ai-department-allow: internal-host
        self.assertEqual(observed['url'], 'https://stage1.example.test/')  # ai-department-allow: internal-host
        self.assertTrue(self.browser.close()['cleanup_confirmed'])
        self.assertEqual(set(self.chrome.pages), {0})

    def test_numbered_staging_is_exact_and_cross_environment_redirect_is_not_silently_accepted(self):
        url = 'https://stage27.example.test/'  # ai-department-allow: internal-host
        _, data = self.browser.call('work_browser_open', {'url': url})
        self.assertEqual(self.browser.call('work_browser_snapshot', {'tab_id': data['tab_id']})[0].url, url)
        self.chrome.pages[data['tab_id']] = 'https://stage1.example.test/'  # ai-department-allow: internal-host
        with self.assertRaisesRegex(WorkBrowserError, 'requested staging environment'):
            self.browser.call('work_browser_snapshot', {'tab_id': data['tab_id']})
        self.assertFalse(self.browser.uncertain)
        self.assertTrue(self.browser.close()['cleanup_confirmed'])

    def test_lost_create_response_uses_exact_private_marker_for_cleanup_not_id_difference(self):
        self.chrome.fail = 'new_page'
        with self.assertRaises(WorkBrowserError): self.open()
        self.chrome.pages[5] = 'https://owner-private.invalid/new-unrelated'
        self.chrome.fail = None
        evidence = self.browser.close()
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertEqual(set(self.chrome.pages), {0, 5})

    def test_admission_changes_before_navigation_prevent_effect_and_cleanup_still_runs(self):
        original = self.chrome.tool
        def tool(name, args, **options):
            result = original(name, args, **options)
            if name == 'new_page': self.allowed = False
            return result
        self.chrome.tool = tool
        with self.assertRaises(WorkBrowserError): self.open()
        self.assertFalse(any(name == 'navigate_page' for name, _ in self.chrome.calls))
        self.assertTrue(self.browser.close()['cleanup_confirmed'])

    def test_external_link_and_credential_control_refused_with_latest_uid_boundary(self):
        tab = self.open()
        self.browser.call('work_browser_snapshot', {'tab_id': tab})
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_5'})
        self.assertFalse(any(name == 'click' for name, _ in self.chrome.calls))
        self.assertFalse(self.browser.uncertain)
        self.browser.call('work_browser_snapshot', {'tab_id': tab})
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_fill', {'tab_id': tab, 'uid': '1_6', 'value': 'secret'})
        self.assertFalse(self.browser.uncertain)
        self.assertEqual(self.browser.failures[-1]['effect_state'], 'none')

    def test_failed_read_and_post_action_observation_allow_fresh_read_without_replaying_effect(self):
        tab = self.open()
        self.chrome.fail = 'take_snapshot'
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_snapshot', {'tab_id': tab})
        self.assertFalse(self.browser.uncertain)
        self.chrome.fail = None
        self.browser.call('work_browser_snapshot', {'tab_id': tab})
        self.chrome.fail = 'take_snapshot'
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
        self.assertFalse(self.browser.uncertain)
        self.assertEqual(self.browser.failures[-1]['effect_state'], 'confirmed')
        self.chrome.fail = None
        self.browser.call('work_browser_snapshot', {'tab_id': tab})
        self.assertEqual(sum(name == 'click' for name, _ in self.chrome.calls), 1)

    def test_effect_freshness_golden_vectors_reject_stale_assertions_and_allow_fresh_recovery(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / 'apps/teams-assistant/work-browser.contract.json').read_bytes())
        for vector in contract['freshness_vectors']:
            with self.subTest(vector=vector['id']):
                chrome = FakeChrome()
                browser = module.WorkBrowser(admission=lambda: None, audit=lambda _: None, transport=lambda: chrome)
                try:
                    _, opened = browser.call('work_browser_open', {'url': URL})
                    tab = opened['tab_id']
                    assertion_status = vector.get('assertion_status', 'passed')
                    assertion = {'text': 'Enabled', 'present': assertion_status == 'passed'}
                    old, _ = browser.call('work_browser_snapshot', {'tab_id': tab,
                        'assertions': [assertion]})
                    operation = vector['input']
                    if vector['post_read_fails']:
                        chrome.fail = 'take_snapshot'
                    if operation == 'unknown_click':
                        chrome.fail = 'click'
                    name, arguments = {
                        'click': ('work_browser_click', {'tab_id': tab, 'uid': '1_3'}),
                        'fill': ('work_browser_fill', {'tab_id': tab, 'uid': '1_2', 'value': 'updated'}),
                        'press_key': ('work_browser_press_key', {'tab_id': tab, 'key': 'Enter'}),
                        'preflight': ('work_browser_click', {'tab_id': tab, 'uid': '999_999'}),
                        'unknown_click': ('work_browser_click', {'tab_id': tab, 'uid': '1_3'}),
                    }[operation]
                    if vector['post_read_fails'] or operation in ('preflight', 'unknown_click'):
                        with self.assertRaises(WorkBrowserError): browser.call(name, arguments)
                    else:
                        browser.call(name, arguments)
                    chrome.fail = None
                    fresh = None
                    if vector['recovery'] != 'none':
                        arguments = {'tab_id': tab}
                        if vector['recovery'] == 'assertions':
                            arguments['assertions'] = [assertion]
                        fresh, _ = browser.call('work_browser_snapshot', arguments)
                    evidence = browser.close()
                    source = old if vector['cite'] == 'old' else fresh
                    claim = {'status': vector.get('status', 'passed'),
                        'checks': [{'status': assertion_status, 'evidence': source.id + ': Enabled'}]}
                    self.assertIs(evidence['uncertain'], vector['uncertain'])
                    self.assertTrue(evidence['cleanup_confirmed'])
                    self.assertEqual(evidence['owned_tabs_remaining'], 0)
                    if vector['accepted']:
                        validate_browser_verification(claim, evidence)
                        retained = retained_browser_evidence(claim, evidence)
                        if vector.get('status') == 'partial':
                            self.assertEqual(retained['observations'][0]['source_id'], old.id)
                        else:
                            self.assertEqual(retained['observations'][0].get('effect_ordinal', 0), evidence.get('effect_ordinal', 0))
                    else:
                        with self.assertRaises(NativeAgentError): validate_browser_verification(claim, evidence)
                finally:
                    browser.close()

    def test_terminal_proof_golden_vectors_require_completed_fresh_parent_assertions(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / 'apps/teams-assistant/work-browser.contract.json').read_bytes())
        for vector in contract['terminal_proof_vectors']:
            with self.subTest(vector=vector['id']):
                chrome = FakeChrome()
                browser = module.WorkBrowser(admission=lambda: None, audit=lambda _: None, transport=lambda: chrome)
                try:
                    _, opened = browser.call('work_browser_open', {'url': URL})
                    tab = opened['tab_id']
                    assertion_status = 'failed' if vector['status'] in ('failed', 'reproduced') else 'passed'
                    assertion = {'text': 'Enabled', 'present': assertion_status == 'passed'}
                    source, _ = browser.call('work_browser_snapshot', {'tab_id': tab, 'assertions': [assertion]})
                    chrome.fail = 'take_snapshot'
                    with self.assertRaises(WorkBrowserError):
                        browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
                    chrome.fail = None
                    if vector['fresh_assertion']:
                        source, _ = browser.call('work_browser_snapshot', {'tab_id': tab, 'assertions': [assertion]})
                    evidence = browser.close()
                    claim = {'status': vector['status'], 'checks': [
                        {'status': status, 'evidence': source.id + ': Enabled'} for status in vector['check_statuses']]}
                    self.assertFalse(evidence['uncertain'])
                    self.assertTrue(evidence['cleanup_confirmed'])
                    self.assertEqual(evidence['owned_tabs_remaining'], 0)
                    self.assertEqual(sum(name == 'click' for name, _ in chrome.calls), 1)
                    if vector['accepted']:
                        validate_browser_verification(claim, evidence)
                    else:
                        with self.assertRaises(NativeAgentError): validate_browser_verification(claim, evidence)
                finally:
                    browser.close()

    def test_lost_effect_response_remains_uncertain_and_no_next_effect_is_dispatched(self):
        tab = self.open()
        self.browser.call('work_browser_snapshot', {'tab_id': tab})
        self.chrome.fail = 'click'
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
        self.assertTrue(self.browser.uncertain)
        self.assertEqual(self.browser.failures[-1]['effect_state'], 'unknown')
        self.chrome.fail = None
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
        self.assertEqual(sum(name == 'click' for name, _ in self.chrome.calls), 1)
        self.assertTrue(self.browser.close()['cleanup_confirmed'])

    def test_fixed_driver_preflight_proof_does_not_taint_a_later_observation(self):
        tab = self.open()
        self.browser.call('work_browser_snapshot', {'tab_id': tab})
        original = self.chrome.tool
        def tool(name, args, **options):
            if name == 'click':
                error = WorkBrowserError('Take a fresh snapshot.', code='element_changed', effect_state='none')
                error.effect_proven = True
                raise error
            return original(name, args, **options)
        self.chrome.tool = tool
        with self.assertRaises(WorkBrowserError):
            self.browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
        self.assertFalse(self.browser.uncertain)
        self.assertEqual(self.browser.failures[-1]['error_code'], 'element_changed')
        self.browser.call('work_browser_snapshot', {'tab_id': tab})

    def test_page_evidence_is_bounded_and_paginated_and_failed_assertion_is_actual(self):
        tab = self.open()
        self.chrome.raw = '\n'.join('uid=1_' + str(i) + ' row "value-' + str(i) + '"' for i in range(400))
        first, data = self.browser.call('work_browser_snapshot', {'tab_id': tab,
            'assertions': [{'text': 'absent-value', 'present': True}]})
        text = json.loads(first.text)
        self.assertLess(len(first.text), 12000)
        self.assertIsNotNone(text['next_line'])
        self.assertEqual(data['checks'][0]['status'], 'failed')
        later, _ = self.browser.call('work_browser_snapshot', {'tab_id': tab, 'start_line': text['next_line']})
        self.assertNotEqual(json.loads(later.text)['snapshot'], text['snapshot'])

    def test_unconfirmed_cleanup_or_timeout_cannot_certify_success(self):
        tab = self.open()
        self.chrome.leave_open = True
        evidence = self.browser.close()
        self.assertFalse(evidence['cleanup_confirmed'])
        with self.assertRaises(NativeAgentError): validate_browser_verification({'status': 'not_run', 'checks': []}, evidence)
        self.assertTrue(self.chrome.stopped)

    def test_long_workflow_remains_bounded_and_receipt_keeps_only_final_assertion_proofs(self):
        tab = self.open()
        for _ in range(module.MAX_CALLS - 1):
            source, _ = self.browser.call('work_browser_snapshot', {'tab_id': tab,
                'assertions': [{'text': 'Enabled', 'present': True}]})
        with self.assertRaises(WorkBrowserError): self.browser.call('work_browser_snapshot', {'tab_id': tab})
        evidence = self.browser.close()
        claim = {'status': 'passed', 'checks': [{'status': 'passed', 'evidence': source.id + ': Enabled'}]}
        validate_browser_verification(claim, evidence)
        kept = retained_browser_evidence(claim, evidence)
        self.assertEqual(kept['observation_count'], 79)
        self.assertEqual(len(kept['observations']), 1)
        self.assertLess(len(json.dumps(kept)), 2000)
        self.assertNotIn('text', kept['observations'][0]['checks'][0])
        self.assertIn('text_sha256', kept['observations'][0]['checks'][0])

    def test_parent_observation_cannot_be_replaced_by_fabricated_test_claims(self):
        tab = self.open()
        source, observation = self.browser.call('work_browser_snapshot', {'tab_id': tab,
            'assertions': [{'text': 'Enabled', 'present': True}]})
        evidence = self.browser.close()
        good = {'status': 'passed', 'checks': [{'name': 'Enabled row', 'status': 'passed', 'evidence': source.id + ': Enabled'}]}
        validate_browser_verification(good, evidence)
        for claim in ({'status': 'passed', 'checks': []},
                      {'status': 'passed', 'checks': [{'status': 'passed', 'evidence': 'I ran E2E'}]},
                      {'status': 'passed', 'checks': [{'status': 'passed', 'evidence': source.id + ': different fact'}]},
                      {'status': 'failed', 'checks': good['checks']}):
            with self.subTest(claim=claim), self.assertRaises(NativeAgentError): validate_browser_verification(claim, evidence)
        evidence['observations'][-1]['sign_in_visible'] = True
        with self.assertRaises(NativeAgentError): validate_browser_verification(good, evidence)


class TransportTests(unittest.TestCase):
    def test_fixed_jenkins_path_vectors_match_driver_and_no_account_header_can_be_forwarded(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / 'apps/teams-assistant/work-browser.contract.json').read_bytes())
        for vector in contract['jenkins_api_vectors']:
            request = vector['request']
            args = (request['method'], example_organization.PROFILE.jenkins_origin + request['path'],
                    request.get('body', '').encode() if request['method'] == 'POST' else None)
            with self.subTest(request=request):
                if vector['allowed']:
                    self.assertEqual(transport.jenkins_request(*args), request)
                else:
                    with self.assertRaises(WorkBrowserError): transport.jenkins_request(*args)
        request = contract['jenkins_api_vectors'][0]['request']
        with self.assertRaises(WorkBrowserError):
            transport.JenkinsBrowserTransport()(request['method'], example_organization.PROFILE.jenkins_origin + request['path'],
                headers={'Authorization': 'PRIVATE_HEADER_CANARY'}, body=None, timeout=20)

    def test_parent_jenkins_transport_rechecks_post_admission_and_preserves_confirmed_queue_on_cleanup_failure(self):
        class Client:
            def __init__(self): self.calls = []; self.clean = True
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def evidence(self): return {'driver_cleanup_confirmed': self.clean, 'owned_targets_remaining': 0 if self.clean else 1}
            def rpc(self, method, arguments, **_):
                self.calls.append((method, arguments))
                value = {'status': 204 if arguments['method'] == 'PREPARE' else 201,
                    'effect_state': 'none' if arguments['method'] == 'PREPARE' else 'confirmed',
                    'body_base64': '', 'location': example_organization.PROFILE.jenkins_origin + '/queue/item/42/'}
                return {'structuredContent': {'jenkins_response': value}}
        client = Client(); admissions = []
        adapter = transport.JenkinsBrowserTransport(factory=lambda: client, admission=lambda: admissions.append(len(client.calls)))
        client.clean = False
        status, headers, raw = adapter('POST', example_organization.PROFILE.jenkins_origin + '/job/web-api/build',
            headers={'Accept': 'application/json'}, body=b'', timeout=20)
        self.assertEqual(status, 201)
        self.assertEqual(headers, {'location': example_organization.PROFILE.jenkins_origin + '/queue/item/42/', 'x-owned-cleanup-confirmed': 'false'})
        self.assertEqual(admissions, [0, 1])
        self.assertEqual([args['method'] for _, args in client.calls], ['PREPARE', 'POST'])
        self.assertEqual(raw, b'')
        self.assertNotIn('jenkins_api', transport.REQUIRED)
        self.assertNotIn('aws_device_approval', transport.REQUIRED)
        client = Client()
        def denied(): raise WorkBrowserError('Requester admission changed.')
        with self.assertRaises(WorkBrowserError):
            transport.JenkinsBrowserTransport(factory=lambda: client, admission=denied)('POST',
                example_organization.PROFILE.jenkins_origin + '/job/web-api/build', headers={}, body=b'', timeout=20)
        self.assertEqual(client.calls, [])

    def test_parent_jenkins_transport_does_not_turn_lost_post_into_an_observed_refusal(self):
        class Client:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def evidence(self): return {'driver_cleanup_confirmed': True, 'owned_targets_remaining': 0}
            def rpc(self, method, arguments, **_):
                return {'structuredContent': {'jenkins_response': {'status': 204 if arguments['method'] == 'PREPARE' else 0,
                    'effect_state': 'none' if arguments['method'] == 'PREPARE' else 'unknown', 'body_base64': ''}}}
        with self.assertRaises(WorkBrowserError) as raised:
            transport.JenkinsBrowserTransport(factory=Client, admission=lambda: None)('POST',
                example_organization.PROFILE.jenkins_origin + '/job/web-api/build', headers={}, body=b'', timeout=20)
        self.assertEqual(raised.exception.effect_state, 'unknown')

    def test_driver_diagnostic_codes_match_shared_vectors_and_unknown_data_is_never_used_as_a_message(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / 'apps/teams-assistant/work-browser.contract.json').read_bytes())
        for vector in contract['error_vectors']:
            result = {'structuredContent': {'error_code': vector['code']},
                      'content': [{'type': 'text', 'text': 'PRIVATE_ERROR_BODY_CANARY'}]}
            self.assertEqual(transport._error_code(result), vector['safe_code'])
            self.assertEqual(transport._error_message(result), vector['message'])
        for structured in (None, [], {'error_code': {}}, {'error_code': ['url_denied']}, {'error_code': 1}):
            self.assertEqual(transport._error_code({'structuredContent': structured}), 'operation_unconfirmed')

    def test_real_bundled_driver_hash_and_empty_owned_inventory_do_not_expose_owner_metadata(self):
        entry = Path(transport.__file__).with_name('work_browser_driver.mjs')
        self.assertEqual(hashlib.sha256(entry.read_bytes()).hexdigest(), transport.ENTRY_SHA256)
        self.assertEqual(module._pages({'content': [], 'structuredContent': {'owned_pages': []}}), {})
        for row in ({'pageId': 1, 'url': URL, 'source': 'popup', 'opener_page_id': 0},
                    {'pageId': 0, 'url': URL, 'source': 'created'}):
            with self.assertRaises(WorkBrowserError):
                module._pages({'structuredContent': {'owned_pages': [row]}})

    def test_installed_metadata_fixed_hash_explicit_profile_and_no_download(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            profile = local / 'Google/Chrome/User Data'
            profile.mkdir(parents=True)
            (profile / 'DevToolsActivePort').write_text('metadata-only')
            entry = local / 'fixed/work_browser_driver.mjs'
            entry.parent.mkdir(parents=True)
            entry.write_text('synthetic fixed-driver fixture')
            with self.assertRaises(WorkBrowserError): transport.discover(local_appdata=local, node=sys.executable, driver=entry)
            with patch.object(transport, 'ENTRY_SHA256', hashlib.sha256(entry.read_bytes()).hexdigest()):
                installed = transport.discover(local_appdata=local, node=sys.executable, driver=entry)
            self.assertEqual(installed.profile, profile)
            self.assertEqual(installed.entrypoint, entry)
            self.assertEqual(installed.node, Path(sys.executable).resolve(strict=True))
            self.assertNotIn('http', str(installed.entrypoint))

    def test_only_selected_node_alias_is_canonicalized_not_profile_or_reviewed_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            physical = local / 'nvm/v22/node.exe'
            physical.parent.mkdir(parents=True); physical.write_bytes(b'installed node fixture')
            alias = local / 'nodejs'; alias.symlink_to(physical.parent, target_is_directory=True)
            profile = local / 'Google/Chrome/User Data'; profile.mkdir(parents=True)
            (profile / 'DevToolsActivePort').write_text('metadata-only')
            entry = local / 'work_browser_driver.mjs'; entry.write_bytes(b'fixed driver fixture')
            with patch.object(transport, 'ENTRY_SHA256', hashlib.sha256(entry.read_bytes()).hexdigest()):
                installed = transport.discover(local_appdata=local, node=alias / 'node.exe', driver=entry)
                self.assertEqual(installed.node, physical)
                linked_entry = local / 'linked-driver.mjs'; linked_entry.symlink_to(entry)
                with self.assertRaises(WorkBrowserError):
                    transport.discover(local_appdata=local, node=alias / 'node.exe', driver=linked_entry)
                profile.rename(local / 'physical-profile')
                profile.symlink_to(local / 'physical-profile', target_is_directory=True)
                with self.assertRaises(WorkBrowserError):
                    transport.discover(local_appdata=local, node=alias / 'node.exe', driver=entry)

    def test_selected_node_missing_directory_and_broken_alias_targets_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            broken = local / 'broken.exe'; broken.symlink_to(local / 'missing.exe')
            for target in (local / 'missing.exe', local, broken, Path('relative.exe')):
                with self.subTest(target=target), self.assertRaises(WorkBrowserError):
                    transport._installed_node(target)

    def test_stdio_real_owned_child_handshake_tool_ids_timeout_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'fixture.py'
            script.write_text('''import json,sys,time
for line in sys.stdin:
 value=json.loads(line)
 if 'id' not in value: continue
 method=value['method']; result={}
 if method=='tools/list': result={'tools':[{'name':n,'inputSchema':{'properties':{'pageId':{'type':'integer'}}}} for n in ''' + repr(sorted(transport.REQUIRED)) + '''],'scope':__import__('os').environ.get('UTOPIA_WORK_BROWSER_SCOPE')}
 elif method=='tools/call':
  if value['params']['name']=='wait_for': time.sleep(.3)
  result={'content':[{'type':'text','text':''}], 'structuredContent':{'owned_pages':[], 'transport_proof':{'browser_version_responded':True,'owned_targets_remaining':0}}}
  if value['params']['name']=='click':
   result['isError']=True; result['structuredContent']['error_code']=value['params']['arguments']['uid']
   result['content']=[{'type':'text','text':'PRIVATE_ERROR_BODY_CANARY'}]
 elif method=='shutdown': result={'cleanup_confirmed':True,'structuredContent':{'transport_proof':{'owned_targets_remaining':0}}}
 print(json.dumps({'jsonrpc':'2.0','id':value['id'],'result':result}),flush=True)
''')
            alias = Path(directory) / 'nodejs'
            alias.symlink_to(Path(sys.executable).parent, target_is_directory=True)
            install = transport.Installation(alias / Path(sys.executable).name, script, Path(directory))
            events = []
            class Consent:
                def __init__(self, **kwargs):
                    self.command = kwargs['command']
                    assert Path(self.command[0]) == Path(sys.executable).resolve(strict=True)
                    assert kwargs['node_sha256'] == hashlib.sha256(Path(self.command[0]).read_bytes()).hexdigest()
                    events.append('constructed')
                def capture_baseline(self): events.append('baseline')
                def arm(self, **kwargs):
                    self_process = kwargs['process']
                    assert self_process.poll() is None
                    self.process = self_process
                    events.append('armed')
                def stop(self, *, attached): events.append(('actual_attachment', attached))
                def cancel_failed_owned_prompt(self):
                    assert self.process.poll() is not None
                    events.append('cancel')
                def close(self): events.append('closed')
                def evidence(self): return {'allow_invoked': True}
            with patch.object(transport, 'ENTRY_SHA256', hashlib.sha256(script.read_bytes()).hexdigest()):
                client = transport.ChromeMCP(install, consent_factory=Consent)
                with client:
                    self.assertIn('tools', client.rpc('tools/list', {}))
                    # The child receives exactly the profile's admitted scope, and nothing broader.
                    self.assertEqual(json.loads(client.rpc('tools/list', {})['scope']), example_organization.PROFILE.browser_scope())
                    self.assertIn('content', client.tool('list_pages', {}))
                    for code in ('navigation_readiness_deadline', 'url_denied', 'PRIVATE_ERROR_DETAIL_CANARY'):
                        expected = transport.ERROR_MESSAGES.get(code, transport.ERROR_MESSAGES['operation_unconfirmed'])
                        with self.assertRaisesRegex(WorkBrowserError, '^' + re.escape(expected) + '$'):
                            client.tool('click', {'pageId': 1, 'uid': code})
                        self.assertEqual(client.evidence()['error_code'], code if code in transport.ERROR_MESSAGES else 'operation_unconfirmed')
                    with self.assertRaises(WorkBrowserError): client.tool('evaluate_script', {})
                    with self.assertRaisesRegex(WorkBrowserError, 'timed out'):
                        client.tool('wait_for', {'pageId': 0, 'text': ['fixture']}, timeout=.01)
                    self.assertIn('content', client.tool('list_pages', {}))
                self.assertIsNotNone(client.process.poll())
                self.assertTrue(client.evidence()['driver_cleanup_confirmed'])
                self.assertEqual(events, ['constructed', 'baseline', 'armed', ('actual_attachment', True), 'closed'])
                self.assertFalse(any(thread.is_alive() for thread in client._readers))
            # A native Allow receipt is not evidence of CDP attachment. Failure
            # stops the watcher and kills only the owned child before cleanup.
            events.clear()
            script.write_text(script.read_text().replace("'browser_version_responded':True", "'browser_version_responded':False"))
            with patch.object(transport, 'ENTRY_SHA256', hashlib.sha256(script.read_bytes()).hexdigest()):
                client = transport.ChromeMCP(install, consent_factory=Consent)
                with self.assertRaisesRegex(WorkBrowserError, 'not verified'):
                    client.__enter__()
            self.assertEqual(events, ['constructed', 'baseline', 'armed', ('actual_attachment', False), 'cancel', 'closed'])


class NativeBridgeTests(unittest.TestCase):
    """Real native session, local authenticated MCP and persisted completion; fake browser/CLI only."""
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_teams_assistant_native_guarded as fixtures
        import test_teams_assistant_native_agent as native_fixtures
        from teams_assistant.investigation import Investigation
        from teams_assistant.knowledge import Knowledge
        self.fixtures, self.native_fixtures = fixtures, native_fixtures
        fixtures.GuardedNativeTests.setUp(self)
        self.config = {'reply_behavior': {'native_execution': True, 'native_workspace': str(self.project.parent),
                                         'native_watched_repositories': []}}
        self.knowledge = Knowledge(self.config, action_state=self.private)
        self.server = Investigation(self.knowledge)
        self.chrome = FakeChrome()
        self.connection_checks = []
        native_fixtures.fresh_listing(self.private)

    def call(self, name, **arguments):
        import urllib.request
        request = urllib.request.Request(self.server.url,
            data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                             'params': {'name': name, 'arguments': arguments}}).encode(),
            headers={'Authorization': 'Bearer ' + self.server.token, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.load(response)['result']
        self.assertFalse(result['isError'], result)
        return json.loads(result['content'][0]['text'])

    def agent(self, runner):
        from teams_assistant.native_agent import NativeAgent
        def connection_check(*args, **kwargs):
            self.connection_checks.append(True)
            return self.native_fixtures.no_connections(*args, **kwargs)
        return NativeAgent(self.config, 'codex', ['/fixture/codex'], self.private,
            runner=runner, self_check=self.native_fixtures.passing_self_check, broker=self.fixtures.FakeBroker,
            procedures=lambda *args, **kwargs: [], home=self.home, memory_taint=self.base / 'taint.json',
            connection_check=connection_check, connection_overrides=self.native_fixtures.no_overrides,
            execution_reader=self.native_fixtures.no_prior_execution,
            browser_factory=lambda **kwargs: module.WorkBrowser(**kwargs, transport=lambda: self.chrome))

    def test_normal_intent_has_no_browser_tools_and_browser_enable_needs_durable_native_action(self):
        self.assertFalse(set(TOOLS) & set(self.server.tool_names))
        with self.assertRaises(ValueError): self.server.enable_work_browser(object())
        from teams_assistant.action_state import ActionSession
        session = ActionSession(self.private, 'native-before-begin', mode='native')
        self.server.bind_request('Work', 'native-before-begin', session=session)
        with self.assertRaises(ValueError): self.server.enable_work_browser(object())
        self.assertFalse(set(TOOLS) & set(self.server.tool_names))

    def test_greeting_and_unrelated_jira_work_never_request_api_or_aws_auth(self):
        runner = self.native_fixtures.Runner(self.native_fixtures.final(status='not_run'), tools=False)
        agent = self.agent(runner)
        for index, (question, conversational) in enumerate((('hello', True), ('Read Jira ENG-123', False))):
            answer, _, _ = agent.investigate(question, request_id='no-unrelated-auth-' + str(index),
                                            conversational=conversational, browser_required=False)
            self.assertEqual(answer['decision'], 'answer')
        self.assertEqual(self.connection_checks, [])

    def test_codex_uses_single_owned_server_observed_assertion_and_persisted_action_capable_receipt(self):
        outer = self
        class Runner(self.native_fixtures.Runner):
            def __call__(self, args, **kwargs):
                from teams_assistant.action_state import retained_attempt
                self_started, _ = retained_attempt(outer.private, 'browser-native', native_only=True)
                outer.assertTrue(self_started)
                outer.assertTrue(set(TOOLS) <= set(outer.server.tool_names))
                outer.assertIn('OWNED CODEX BROWSER', kwargs['input'])
                outer.assertIn('RETIRED EXECUTION CHECK', kwargs['input'])
                outer.assertIn('features.browser_use=false', args)
                outer.assertIn('features.apps=false', args)
                outer.assertNotIn('features.browser_use=true', args)
                tab = outer.call('work_browser_open', url=URL)['browser']['tab_id']
                for _ in range(17):
                    outer.call('work_browser_snapshot', tab_id=tab)
                payload = outer.call('work_browser_snapshot', tab_id=tab,
                                     assertions=[{'text': 'Enabled', 'present': True}])
                source_id = payload['sources'][0]['id']
                self.result = outer.native_fixtures.final(status='passed')
                self.result['verification']['checks'] = [{'name': 'Expected row visible', 'status': 'passed',
                    'evidence': source_id + ': Enabled was observed.'}]
                return super().__call__(args, **kwargs)
        runner = Runner(command='cat notes.md')
        answer, sources, metadata = self.agent(runner).investigate('Verify stage1 in the browser',
            request_id='browser-native', browser_required=True, tool_server=self.server)
        self.assertEqual(answer['decision'], 'answer')
        self.assertEqual(self.connection_checks, [])
        self.assertEqual(metadata['verification']['status'], 'passed')
        self.assertTrue(metadata['work_browser']['cleanup_confirmed'])
        self.assertEqual(self.chrome.pages, {0: 'https://owner-private.invalid/mail'})
        self.assertTrue(write_capable(metadata['audit']['invoked_tools']))
        self.assertIn('work_browser', sources[0].text)
        from teams_assistant.native_agent import load_native_completion
        restored = load_native_completion(self.private, 'browser-native', 'Verify stage1 in the browser')
        self.assertEqual(restored[2]['work_browser'], metadata['work_browser'])
        from teams_assistant.native_audit import AUDIT_NAME
        audit = [json.loads(line) for line in (self.private / AUDIT_NAME).read_text().splitlines()]
        end = [item for item in audit if item.get('event') == 'native_run' and item.get('phase') == 'end'][-1]
        self.assertFalse(end['tool_audit']['all_read_only'])
        self.assertEqual(end['browser_observations'], 18)
        self.assertEqual(metadata['work_browser']['observation_count'], 18)
        self.assertEqual(len(metadata['work_browser']['observations']), 1)
        self.assertEqual(sum(item.get('event') == 'native_browser' for item in audit), 38)

    def test_cli_failure_after_browser_effect_still_closes_owned_tab_and_retains_hold(self):
        def runner(*args, **kwargs):
            self.call('work_browser_open', url=URL)
            raise NativeAgentError('Synthetic CLI failure after browser action.')
        answer, _, metadata = self.agent(runner).investigate('Verify stage1 in browser',
            request_id='browser-cli-failure', browser_required=True, tool_server=self.server)
        self.assertEqual(answer['decision'], 'blocked')
        self.assertTrue(metadata.get('held'))
        self.assertTrue(self.chrome.stopped)
        self.assertEqual(set(self.chrome.pages), {0})

    def test_held_browser_result_retains_actual_thirty_tool_audit_and_cleanup_across_restore(self):
        outer = self
        class Runner(outer.native_fixtures.Runner):
            def __call__(inner, args, **kwargs):
                tab = outer.call('work_browser_open', url=URL)['browser']['tab_id']
                outer.call('work_browser_snapshot', tab_id=tab)
                outer.call('work_browser_click', tab_id=tab, uid='1_3')
                outer.call('work_browser_snapshot', tab_id=tab)
                outer.chrome.fail = 'click'
                with outer.assertRaises(WorkBrowserError):
                    outer.server.work_browser.call('work_browser_click', {'tab_id': tab, 'uid': '1_3'})
                outer.chrome.fail = None
                result = super().__call__(args, **kwargs)
                events = [json.loads(line) for line in result.stdout.splitlines()]
                tools = [{'type': 'item.completed', 'item': {'id': 'observed-' + str(i),
                    'type': 'mcp_tool_call', 'server': 'utopia_work', 'tool': 'read_owner_procedures',
                    'arguments': {}, 'result': {'isError': False}, 'status': 'completed'}}
                    for i in range(30)]
                result.stdout = '\n'.join(json.dumps(item) for item in tools + [
                    item for item in events if item.get('item', {}).get('type') != 'command_execution'])
                return result
        answer, _, metadata = self.agent(Runner(outer.native_fixtures.final(status='not_run'))).investigate(
            'Verify the requested staging journey', request_id='held-observed-audit',
            browser_required=True, tool_server=self.server)
        self.assertTrue(metadata['held'])
        self.assertEqual(metadata['audit']['completed_tools'], 30)
        self.assertEqual(metadata['work_browser']['calls'], 5)
        self.assertTrue(metadata['work_browser']['uncertain'])
        self.assertTrue(metadata['work_browser']['cleanup_confirmed'])
        self.assertEqual(metadata['work_browser']['owned_tabs_remaining'], 0)
        self.assertIn('30 completed tool calls', answer['reply'])
        from teams_assistant.native_agent import load_native_completion
        restored = load_native_completion(self.private, 'held-observed-audit', 'Verify the requested staging journey')
        self.assertEqual(restored[2]['audit'], metadata['audit'])
        self.assertEqual(restored[2]['work_browser'], metadata['work_browser'])
        self.assertEqual(restored[2]['audit_record_sha256'], metadata['audit_record_sha256'])

    def test_cleanup_serializes_with_inflight_native_mcp_request(self):
        from teams_assistant.action_state import ActionSession
        session = ActionSession(self.private, 'inflight-browser', mode='native')
        session.begin('native', {'provider': 'codex', 'run': 'a' * 24, 'workspace': 'b' * 64})
        self.server.bind_request('Browser work', 'inflight-browser', session=session)
        self.server.enable_work_browser(module.WorkBrowser(admission=lambda: None, audit=lambda _: None,
                                                          transport=lambda: self.chrome))
        started, release, closed = threading.Event(), threading.Event(), threading.Event()
        original = self.chrome.tool
        def tool(name, args, **kwargs):
            if name == 'navigate_page':
                started.set()
                if not release.wait(5): raise WorkBrowserError('Synthetic test wait timed out.')
            return original(name, args, **kwargs)
        self.chrome.tool = tool
        def dispatch():
            self.server._request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'work_browser_open', 'arguments': {'url': URL}}})
        caller = threading.Thread(target=dispatch)
        caller.start()
        self.assertTrue(started.wait(5))
        def cleanup():
            self.server.close_work_browser(); closed.set()
        closer = threading.Thread(target=cleanup)
        closer.start()
        self.assertFalse(closed.wait(.03))
        release.set()
        caller.join(5); closer.join(5)
        self.assertFalse(caller.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(self.server.browser_evidence['cleanup_confirmed'])
        self.assertEqual(set(self.chrome.pages), {0})


if __name__ == '__main__':
    unittest.main()
