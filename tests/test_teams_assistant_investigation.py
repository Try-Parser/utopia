"""Offline authenticated MCP investigation and readonly source boundaries."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import org_profile
from teams_assistant import investigation as module
from teams_assistant.knowledge import Knowledge, Source


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base / 'work-project'
        (self.project / 'src').mkdir(parents=True)
        (self.project / 'src' / 'service.py').write_text('def recover():\n    return "WORK_CANARY durable retries"\n', encoding='utf-8')
        self.knowledge = Knowledge({'reply_behavior': {'work_folders': [str(self.project)]}})
        self.knowledge.activity.roots = {}
        self.broker = self.enterContext(module.Investigation(self.knowledge))

    def rpc(self, method, params=None, **headers):
        body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}).encode()
        auth = {'Authorization': 'Bearer ' + self.broker.token, 'Content-Type': 'application/json', **headers}
        request = urllib.request.Request(self.broker.url, data=body, headers=auth)
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read()
            self.assertLessEqual(len(raw), module.MAX_RESPONSE)
            return json.loads(raw) if raw else None

    def call(self, name, **arguments):
        result = self.rpc('tools/call', {'name': name, 'arguments': arguments})['result']
        return result, json.loads(result['content'][0]['text']) if not result['isError'] else None

    def workspace(self):
        _, payload = self.call('list_workspaces')
        self.assertNotIn(str(self.project), repr(payload))
        return payload['workspaces'][0]['id']

    def test_contract_checksum_and_vectors(self):
        raw = (Path(__file__).resolve().parents[1] / 'apps/teams-assistant/investigation.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '22ea28044fbf9652a1ef5ddf7cfb64734c9c1137f8bc624905423521b8ac0e1d'.lower())
        contract = json.loads(raw)
        self.assertEqual(tuple(contract['tools']), module.TOOLS)
        self.assertEqual(contract['limits'], {'calls': module.MAX_CALLS, 'seconds': module.MAX_SECONDS, 'request_bytes': module.MAX_REQUEST, 'file_bytes': module.MAX_FILE, 'response_bytes': module.MAX_RESPONSE})
        for vector in contract['vectors']:
            if 'path' in vector:
                self.assertEqual(module._path_allowed(vector['path']), vector['allowed'], vector['name'])
            else:
                self.assertEqual(vector['tool'] in module.TOOLS, vector['allowed'])

    def test_real_http_handshake_list_search_then_read_registers_actual_sources(self):
        initialize = self.rpc('initialize', {'protocolVersion': '2025-03-26'})
        self.assertEqual(initialize['result']['serverInfo']['name'], 'utopia_work')
        self.assertIsNone(self.rpc('notifications/initialized'))
        listed = self.rpc('tools/list')['result']['tools']
        self.assertEqual([item['name'] for item in listed], list(self.broker.tool_names))
        workspace = self.workspace()
        _, found = self.call('search_work', query='durable retries', workspace_id=workspace)
        self.assertEqual(found['matches'][0]['path'], 'src/service.py')
        _, read = self.call('read_work_file', workspace_id=workspace, path=found['matches'][0]['path'])
        self.assertIn('WORK_CANARY', read['sources'][0]['text'])
        self.assertTrue(all(source.url == '' for source in self.broker.sources))
        self.assertEqual(self.broker.calls, 3)
        self.assertTrue({source['id'] for source in read['sources']} <= {source.id for source in self.broker.sources})

    def test_unknown_workspace_gives_fixed_guidance_then_catalog_id_or_omission_works(self):
        query = 'PRIVATE_QUERY_CANARY'
        for selector in (self.project.name, str(self.project), 'PRIVATE_SELECTOR_CANARY'):
            result, _ = self.call('search_work', query=query, workspace_id=selector)
            self.assertTrue(result['isError'])
            payload = json.loads(result['content'][0]['text'])
            self.assertEqual(payload['error_code'], 'unknown_workspace')
            self.assertIn('list_workspaces', payload['message'])
            self.assertIn('omit workspace_id', payload['message'])
            self.assertNotIn(selector, repr(result))
        evidence = self.broker.tool_error_evidence()
        self.assertEqual(evidence['total'], 3)
        self.assertFalse(evidence['truncated'])
        for entry in evidence['errors']:
            self.assertEqual(entry, {'tool': 'search_work', 'error_code': 'unknown_workspace',
                'category': 'validation', 'argument_fields_valid': True,
                'fields_present': ['query', 'workspace_id'], 'workspace_id_supplied': True,
                'workspace_recognized': False})
        self.assertNotIn(query, repr(evidence))
        self.assertNotIn(hashlib.sha256(query.encode()).hexdigest(), repr(evidence))
        workspace = self.workspace()
        for arguments in ({'workspace_id': workspace}, {}):
            result, payload = self.call('search_work', query='durable retries', **arguments)
            self.assertFalse(result['isError'])
            self.assertEqual(payload['matches'][0]['path'], 'src/service.py')
        self.assertEqual(self.broker.tool_error_evidence(), evidence)
        catalog = self.rpc('tools/list')['result']['tools']
        description = next(item['description'] for item in catalog if item['name'] == 'search_work')
        self.assertIn('opaque ID returned by list_workspaces', description)
        self.assertIn('omit', description)

    def test_only_explicit_validation_sites_produce_fixed_actionable_codes(self):
        workspace = self.workspace()
        cases = [('search_work', {}, 'missing_work_argument'),
                 ('search_work', {'query': ''}, 'invalid_work_query'),
                 ('search_work', {'query': '!!!'}, 'missing_query_terms'),
                 ('list_workspaces', {'offset': -1}, 'invalid_workspace_page'),
                 ('read_work_file', {'workspace_id': workspace, 'path': '../PRIVATE_PATH_CANARY'}, 'invalid_work_path'),
                 ('search_work', ['PRIVATE_ARGUMENT_CANARY'], 'invalid_tool_arguments'),
                 ('search_work', {'query': 'PRIVATE_QUERY_CANARY', 'PRIVATE_FIELD_CANARY': 'PRIVATE_VALUE_CANARY'}, 'invalid_tool_arguments'),
                 ('PRIVATE_TOOL_CANARY', {'PRIVATE_FIELD_CANARY': 'PRIVATE_VALUE_CANARY'}, 'invalid_tool_arguments')]
        for name, arguments, code in cases:
            with self.subTest(code=code):
                response = self.rpc('tools/call', {'name': name, 'arguments': arguments})['result']
                self.assertTrue(response['isError'])
                self.assertEqual(json.loads(response['content'][0]['text'])['error_code'], code)
                self.assertNotIn('CANARY', repr(response))
        errors = self.broker.tool_error_evidence()['errors']
        self.assertFalse(errors[0]['argument_fields_valid'])
        self.assertTrue(errors[4]['workspace_recognized'])
        self.assertFalse(errors[-3]['argument_fields_valid'])
        self.assertEqual(errors[-3]['fields_present'], [])
        self.assertEqual(errors[-2]['fields_present'], ['query'])
        self.assertFalse(errors[-2]['argument_fields_valid'])
        self.assertEqual(errors[-1]['tool'], 'unknown_tool')
        self.assertEqual(errors[-1]['fields_present'], [])
        self.assertNotIn('CANARY', repr(errors))
        self.assertEqual(self.broker.sources, [])

    def test_arbitrary_private_exceptions_remain_generic_and_do_not_enter_diagnostics_or_logs(self):
        query = 'PRIVATE_QUERY_CANARY'
        private = 'PRIVATE_EXCEPTION_CANARY /private/account/settings token=PRIVATE_VALUE_CANARY'
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            for failure in (ValueError('Unknown workspace'), ValueError(private), TypeError(private),
                            KeyError(private), OSError(private), UnicodeError(private), RecursionError(private)):
                with patch.object(self.knowledge, 'search_connected', side_effect=failure):
                    result, _ = self.call('search_connected_sources', query=query)
                self.assertEqual(result['content'][0]['text'], 'Work source unavailable or request denied')
                self.assertTrue(result['isError'])
        evidence = self.broker.tool_error_evidence()
        self.assertEqual(evidence['total'], 7)
        self.assertTrue(all(entry['error_code'] == 'work_source_unavailable' for entry in evidence['errors']))
        self.assertTrue(all(entry['category'] == 'unavailable_or_denied' for entry in evidence['errors']))
        retained = repr(evidence) + stdout.getvalue() + stderr.getvalue()
        for value in (private, query, 'CANARY', hashlib.sha256(query.encode()).hexdigest()):
            self.assertNotIn(value, retained)
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(stderr.getvalue(), '')
        self.assertEqual(self.broker.sources, [])
        self.assertEqual(self.broker.queried, set())

    def test_diagnostics_do_not_discover_workspaces_or_claim_unobserved_membership(self):
        self.broker._workspaces = None
        with patch.object(self.broker, '_discover', side_effect=AssertionError('Diagnostics must not discover')):
            with patch.object(self.broker, '_call', side_effect=OSError('PRIVATE_EXCEPTION_CANARY')):
                result, _ = self.call('search_work', query='PRIVATE_QUERY_CANARY', workspace_id='PRIVATE_SELECTOR_CANARY')
        self.assertTrue(result['isError'])
        entry = self.broker.tool_error_evidence()['errors'][0]
        self.assertTrue(entry['workspace_id_supplied'])
        self.assertIsNone(entry['workspace_recognized'])
        self.assertIsNone(self.broker._workspaces)
        self.assertNotIn('CANARY', repr(entry))

    def test_tool_error_evidence_is_bounded_detached_and_preserves_call_budget(self):
        self.broker.max_calls = module.MAX_TOOL_ERRORS + 1
        for _ in range(module.MAX_TOOL_ERRORS + 3):
            self.assertTrue(self.call('PRIVATE_TOOL_CANARY', query='PRIVATE_QUERY_CANARY')[0]['isError'])
        evidence = self.broker.tool_error_evidence()
        self.assertEqual(evidence['total'], module.MAX_TOOL_ERRORS + 3)
        self.assertEqual(len(evidence['errors']), module.MAX_TOOL_ERRORS)
        self.assertTrue(evidence['truncated'])
        self.assertEqual(self.broker.calls, module.MAX_TOOL_ERRORS + 1)
        evidence['errors'][0]['fields_present'].append('PRIVATE_FIELD_CANARY')
        evidence['errors'][0]['error_code'] = 'PRIVATE_MUTATION_CANARY'
        evidence['errors'].clear()
        self.assertNotIn('CANARY', repr(self.broker.tool_error_evidence()))
        self.assertEqual(len(self.broker.tool_error_evidence()['errors']), module.MAX_TOOL_ERRORS)
        self.assertEqual(self.broker.sources, [])
        self.assertNotIn('tool_error_evidence', self.broker.tool_names)

    def test_budget_refusal_is_recorded_without_arguments_or_new_sources(self):
        self.broker.max_calls = 0
        result, _ = self.call('search_work', query='PRIVATE_QUERY_CANARY')
        self.assertEqual(result['content'][0]['text'], 'Investigation call budget reached')
        self.assertEqual(self.broker.calls, 0)
        entry = self.broker.tool_error_evidence()['errors'][0]
        self.assertEqual(entry['error_code'], 'call_budget_reached')
        self.assertEqual(entry['category'], 'budget')
        self.assertEqual(entry['fields_present'], ['query'])
        self.assertNotIn('CANARY', repr(entry))
        self.assertEqual(self.broker.sources, [])

    def test_browser_metadata_is_registered_with_honest_coverage(self):
        from teams_assistant.browser import WorkBrowser, CHROMIUM_EPOCH
        from contextlib import closing
        import sqlite3
        local = self.base / 'browser-data'
        history = local / 'Google/Chrome/User Data/Default/History'
        history.parent.mkdir(parents=True)
        with closing(sqlite3.connect(history)) as db, db:
            db.execute('CREATE TABLE urls(url TEXT,title TEXT,last_visit_time INTEGER)')
            db.execute('INSERT INTO urls VALUES(?,?,?)', ('https://teams.microsoft.com/v2/?secret=PRIVATE_QUERY_CANARY', 'Teams work', int((1800000000 + CHROMIUM_EPOCH) * 1000000)))
        self.knowledge.browser = WorkBrowser({}, local_appdata=local, clock=lambda:1800000000)
        result, payload = self.call('search_work_browser', query='Teams')
        self.assertFalse(result['isError'])
        self.assertEqual(payload['sources'][0]['origin'], 'browser')
        self.assertNotIn('PRIVATE_QUERY_CANARY', repr(payload))
        self.assertFalse(payload['availability']['browser']['live_contents'])
        self.assertTrue(payload['availability']['browser']['partial'])
        self.assertEqual(self.broker.sources[0].id, payload['sources'][0]['id'])
        self.assertEqual(self.broker.calls, 1)

    def test_browser_unknown_paths_and_hosts_never_become_arguments(self):
        for arguments in ({'query':'Teams','path':'outside/History'}, {'query':'Teams','host':'personal.invalid'}):
            result, _ = self.call('search_work_browser', **arguments)
            self.assertTrue(result['isError'])
        del self.knowledge.browser
        result, payload = self.call('search_work_browser', query='Teams')
        self.assertFalse(result['isError'])
        self.assertEqual(payload['availability']['browser']['state'], 'unavailable')
        self.assertEqual(payload['sources'], [])

    def test_http_auth_host_origin_and_body_limits(self):
        for headers, status in (({'Authorization': 'Bearer wrong'}, 403), ({'Host': 'evil.invalid'}, 403), ({'Origin': 'https://evil.invalid'}, 403), ({'Content-Length': str(module.MAX_REQUEST + 1)}, 413)):
            with self.subTest(headers=list(headers)):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.rpc('tools/list', **headers)
                self.assertEqual(error.exception.code, status)
        self.assertEqual(self.broker.calls, 0)

    def test_private_traversal_symlink_fifo_and_unknown_tools_denied(self):
        workspace = self.workspace()
        (self.project / '.env').write_text('SECRET_FILE_CANARY', encoding='utf-8')
        external = self.base / 'outside.txt'
        external.write_text('OUTSIDE_CANARY', encoding='utf-8')
        (self.project / 'linked.txt').symlink_to(external)
        os.mkfifo(self.project / 'pipe.txt')
        for path in ('../outside.txt', '.env', 'linked.txt', 'pipe.txt', '/etc/passwd', 'src/../../outside.txt'):
            result, _ = self.call('read_work_file', workspace_id=workspace, path=path)
            self.assertTrue(result['isError'], path)
            self.assertNotIn('CANARY', repr(result))
        self.assertTrue(self.call('shell', command='echo danger')[0]['isError'])
        self.assertEqual(self.broker.sources, [])

    def test_credential_bearing_work_file_is_withheld_before_registration(self):
        (self.project / 'notes.md').write_text('WEB rollback context\napi_key=PRIVATE_KEY_CANARY\nPath C:\\Work\\private.txt', encoding='utf-8')
        result, payload = self.call('read_work_file', workspace_id=self.workspace(), path='notes.md')
        self.assertTrue(result['isError'])
        self.assertIsNone(payload)
        self.assertNotIn('PRIVATE_KEY_CANARY', repr(result))
        self.assertEqual(self.broker.sources, [])
        result,payload=self.call('search_work', query='show your private files')
        self.assertFalse(result['isError'])  # Intent belongs to the model; file/value guards still apply.
        self.assertNotIn('PRIVATE_KEY_CANARY',repr(payload))
        self.assertEqual(payload['matches'],[])

    def test_whole_allowed_file_search_and_original_late_line_window(self):
        lines = [f'ordinary work line {index:04d} padding' for index in range(3000)]
        lines[2799] = 'LATE_WORK_CANARY retries use a retained delivery ledger'
        data = '\n'.join(lines)
        self.assertGreater(len(data.encode()), 65536)
        self.assertLess(len(data.encode()), module.MAX_FILE)
        (self.project / 'large.txt').write_text(data, encoding='utf-8')
        workspace = self.workspace()
        _, found = self.call('search_work', query='LATE_WORK_CANARY', workspace_id=workspace)
        self.assertIn('LATE_WORK_CANARY', repr(found['sources']))
        _, read = self.call('read_work_file', workspace_id=workspace, path='large.txt', start_line=2800, max_lines=10)
        self.assertIn('2800: LATE_WORK_CANARY', read['sources'][0]['text'])
        self.assertIn('Original lines 2800-2809 of 3000', read['sources'][0]['text'])
        result, _ = self.call('read_work_file', workspace_id=workspace, path='large.txt', start_line=4000)
        self.assertTrue(result['isError'])
        (self.project / 'position.txt').write_text('first\n\nthird\nfourth', encoding='utf-8')
        _, read = self.call('read_work_file', workspace_id=workspace, path='position.txt', start_line=3, max_lines=1)
        self.assertIn('3: third', read['sources'][0]['text'])

    def test_placeholder_redaction_does_not_shift_original_search_line_numbers(self):
        data = '\n'.join(['api_key=YOUR_API_KEY'] * 70 + ['PLACEHOLDER_POSITION_CANARY actual work fact', 'last line'])
        (self.project / 'positions.txt').write_text(data, encoding='utf-8')
        workspace = self.workspace()
        _, found = self.call('search_work', query='PLACEHOLDER_POSITION_CANARY', workspace_id=workspace)
        self.assertIn('71: PLACEHOLDER_POSITION_CANARY', repr(found['sources']))
        _, read = self.call('read_work_file', workspace_id=workspace, path='positions.txt', start_line=71, max_lines=1)
        self.assertIn('71: PLACEHOLDER_POSITION_CANARY', read['sources'][0]['text'])

    def test_runtime_code_redaction_preserves_unrelated_logic_and_original_lines(self):
        code = {
            'service.py': ('token = request.headers.get("Authorization")\n'
                           'password: str = request.form["password"]\n'
                           'config = {"password": """PY_MULTILINE_CREDENTIAL_CANARY\n'
                           'SECOND_SECRET_LINE_CANARY"""}\n'
                           'client = Client(api_key=secret_provider())\n'
                           'def authenticate(token: str, password="ARG_CREDENTIAL_CANARY"):\n'
                           '    return token\n'
                           'def recover():\n'
                           '    return "DURABLE_WORK_LOGIC_CANARY"\n'),
            'service.js': ('const token = request.headers.get("Authorization");\n'
                           'const password = "JS_ACTUAL_CREDENTIAL_CANARY";\n'
                           'function recover() { return "DURABLE_WORK_LOGIC_CANARY"; }\n'),
            'Service.java': ('String token = request.getHeader("Authorization");\n'
                             'String password = "JAVA_ACTUAL_CREDENTIAL_CANARY";\n'
                             'String recover() { return "DURABLE_WORK_LOGIC_CANARY"; }\n'),
        }
        workspace = self.workspace()
        for name, raw in code.items():
            (self.project / name).write_text(raw, encoding='utf-8')
            with self.subTest(name=name):
                result, payload = self.call('read_work_file', workspace_id=workspace, path=name)
                self.assertFalse(result['isError'])
                self.assertIn('DURABLE_WORK_LOGIC_CANARY', repr(payload))
                for secret in ('PY_MULTILINE_CREDENTIAL_CANARY', 'SECOND_SECRET_LINE_CANARY', 'ARG_CREDENTIAL_CANARY', 'JS_ACTUAL_CREDENTIAL_CANARY', 'JAVA_ACTUAL_CREDENTIAL_CANARY'):
                    self.assertNotIn(secret, repr(payload))
                _, found = self.call('search_work', query='DURABLE_WORK_LOGIC_CANARY', workspace_id=workspace)
                self.assertTrue(any('DURABLE_WORK_LOGIC_CANARY' in source['text'] for source in found['sources']))
        _, lines = self.call('read_work_file', workspace_id=workspace, path='service.py', start_line=9, max_lines=1)
        self.assertIn('9:     return "DURABLE_WORK_LOGIC_CANARY"', lines['sources'][0]['text'])
        for name, raw in {'ambiguous.java': 'String password = """\nJAVA_MULTILINE_CREDENTIAL_CANARY\n""";\n', 'ambiguous.js': 'const password = `\nJS_TEMPLATE_CREDENTIAL_CANARY\n`;\n'}.items():
            (self.project / name).write_text(raw, encoding='utf-8')
            result, _ = self.call('read_work_file', workspace_id=workspace, path=name)
            self.assertTrue(result['isError'])
            self.assertNotIn('CREDENTIAL_CANARY', repr(result))

    def test_harmless_html_doctype_keeps_normal_work_file_readable(self):
        (self.project / 'index.html').write_text('<!DOCTYPE html><html><body>HTML_WORK_RECOVERY_CANARY</body></html>', encoding='utf-8')
        result, payload = self.call('read_work_file', workspace_id=self.workspace(), path='index.html')
        self.assertFalse(result['isError'])
        self.assertIn('HTML_WORK_RECOVERY_CANARY', repr(payload))

    def test_call_time_and_registry_budgets(self):
        workspace = self.workspace()
        (self.project / 'many.txt').write_text('\n'.join('line ' + str(i) for i in range(100)), encoding='utf-8')
        for line in range(1, 18):
            self.call('read_work_file', workspace_id=workspace, path='many.txt', start_line=line, max_lines=1)
        self.assertEqual(len(self.broker.sources), 16)
        self.broker.calls = module.MAX_CALLS
        self.assertTrue(self.call('list_workspaces')[0]['isError'])
        self.broker._started -= module.MAX_SECONDS + 1
        response = self.rpc('tools/list')
        self.assertEqual(response['error']['message'], 'Investigation time budget reached')

    def collection_profile(self, collection):
        """The example organization with its work collection (organization.work_collection) in this test's folder."""
        config = example_organization.config()
        config['organization']['work_collection'] = str(collection)
        return org_profile.installed(org_profile.OrganizationProfile.from_config(config))

    def test_auto_discovers_git_workspaces_without_git_head(self):
        home = self.base / 'home'
        repo = home / 'Desktop/projects/discovered-work'
        (repo / '.git').mkdir(parents=True)
        broker = module.Investigation(Knowledge({}))
        with self.collection_profile(home / 'Desktop/projects'):
            discovered = broker._discover()
        self.assertEqual([value['name'] for value in discovered.values()], ['discovered-work'])
        with org_profile.installed(org_profile.EMPTY):   # No configured collection: nothing outside configured roots.
            self.assertEqual(module.Investigation(Knowledge({}))._discover(), {})

    def test_current_activity_includes_discovered_workspaces_and_known_collection_only(self):
        home = self.base / 'home'
        collection = home / 'Desktop/projects'
        repo = collection / 'discovered-work'
        (repo / '.git').mkdir(parents=True)
        captured = {}
        class ActivityProbe:
            def __init__(probe, config, **_kwargs):
                captured['config'] = config
                probe.collection_roots = ()
            def search(probe, _query, **kwargs):
                captured['collections'] = probe.collection_roots
                return []
            def status(probe):
                return {'state': 'available'}
        with self.collection_profile(collection), patch('teams_assistant.work_activity.WorkActivity', ActivityProbe):
            self.broker._workspaces = None
            self.call('current_activity')
        roots = [item['root'] for item in captured['config']['repositories']]
        self.assertIn(str(repo), roots)
        self.assertEqual(captured['collections'], (collection,))
        self.assertNotIn(home, captured['collections'])

    def test_explicit_history_tool_uses_original_day_anchor_over_rewritten_query(self):
        from datetime import datetime
        self.assertIsNone(self.broker.requested_day)
        sessions = self.base / 'sessions'
        sessions.mkdir()
        now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        rows = [{'type': 'session_meta', 'payload': {'cwd': str(self.project)}},
                {'type': 'response_item', 'timestamp': '2026-10-29T12:00:00+08:00', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': 'YESTERDAY_BROKER_WORK_CANARY'}]}},
                {'type': 'response_item', 'timestamp': '2026-10-30T00:10:00+08:00', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': 'TODAY_BROKER_WORK_CANARY'}]}}]
        file = sessions / 'ongoing.jsonl'
        file.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
        os.utime(file, (now.timestamp(), now.timestamp()))
        self.knowledge.activity.roots = {'codex': sessions}
        self.knowledge.activity.clock = lambda: now
        self.broker.requested_day = '2026-10-29'
        result, payload = self.call('current_activity', query='What are we working on today?')
        self.assertFalse(result['isError'])
        self.assertIn('YESTERDAY_BROKER_WORK_CANARY', repr(payload['sources']))
        self.assertNotIn('TODAY_BROKER_WORK_CANARY', repr(payload['sources']))
        self.assertEqual(payload['availability']['day'], '2026-10-29')
        self.assertTrue(self.call('current_activity', query='history', day='2026-10-30')[0]['isError'])
        self.broker.requested_day = None
        _, payload = self.call('current_activity', query='Why cant you access Claude or Codex history?', day='2026-10-29')
        self.assertIn('YESTERDAY_BROKER_WORK_CANARY', repr(payload['sources']))
        self.knowledge.activity.config['reply_behavior']['daily_activity'] = False
        _, payload = self.call('current_activity', query='History again?', day='2026-10-29')
        self.assertEqual(payload['sources'], [])
        self.assertEqual(payload['availability']['state'], 'disabled')

    def test_provider_returned_record_counts_follow_actual_registered_wire_sources(self):
        sources = [Source('owner-codex', 'Project: visible work update 2026-10-29', 'Requested local work day 2026-10-29. Local Codex visible work update at 2026-10-29 12:00.\nI worked on recovery.', '', 'activity'),
                   Source('owner-claude', 'Project: reported work 2026-10-29', 'Requested local work day 2026-10-29. Local Claude reported work at 2026-10-29 13:00.\nI worked on billing.', '', 'activity')]
        availability = {'providers': {'codex': {'work_records': 1, 'returned_records': 1, 'state': 'partial'}, 'claude': {'work_records': 1, 'returned_records': 1, 'state': 'partial'}}}
        with patch.object(module, 'MAX_REGISTERED', 1):
            result = self.broker._emit(sources=sources, availability=availability)
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['availability']['providers']['codex']['returned_records'], 1)
        self.assertEqual(payload['availability']['providers']['claude']['returned_records'], 0)
        self.assertEqual([source['id'] for source in payload['sources']], ['owner-codex'])
        self.assertEqual([source.id for source in self.broker.sources], ['owner-codex'])
        self.assertTrue(payload['partial'])

    def test_escaping_heavy_response_never_registers_hidden_evidence(self):
        source = Source('escape-source', 'Escaping fixture', '\\"' * 14000, '', 'local')
        with patch.object(self.knowledge, 'search_connected', return_value=[source]):
            result, payload = self.call('search_connected_sources', query='escaping fixture')
        self.assertFalse(result['isError'])
        returned = {item['id'] for item in payload['sources']}
        self.assertEqual(returned, {item.id for item in self.broker.sources})
        self.assertTrue(payload.get('partial'))

    def test_connected_tool_bypasses_legacy_activity_route(self):
        source = Source('jira-ENG-123', 'ENG-123: recovery', 'Current ticket context only.', 'https://example.atlassian.net/browse/ENG-123', 'jira')
        with patch.object(self.knowledge, 'search', side_effect=AssertionError('Legacy activity shortcut')), \
                patch.object(self.knowledge, 'search_connected', return_value=[source]) as connected:
            result, payload = self.call('search_connected_sources', query='DSM yesterday ENG-123')
        self.assertFalse(result['isError'])
        connected.assert_called_once_with('DSM yesterday ENG-123')
        self.assertEqual(payload['sources'][0]['origin'], 'jira')

    def test_activity_enrichment_keeps_two_provider_reports_and_live_ticket_authority_separate(self):
        reports = [Source('codex-owner', 'Project: visible work update 2026-10-29',
                    'Requested local work day 2026-10-29. Local Codex visible work update.\nWorked on ENG-123 ENG-124 ENG-125 ENG-126 OTHER-9.', '', 'activity'),
                   Source('claude-owner', 'Project: reported work 2026-10-29',
                    'Requested local work day 2026-10-29. Local Claude reported work.\nReviewed ENG-127.', '', 'activity'),
                   Source('stage-only', 'Project: observed work stage 2026-10-29', 'Command stage ENG-999.', '', 'activity')]
        self.knowledge.atlassian = {'projects': ['ENG']}
        requests = []
        def transport(url, headers, max_bytes):
            requests.append(url)
            key = url.split('/issue/')[1].split('?')[0]
            return {'key': key, 'fields': {'project': {'key': 'ENG'}, 'summary': 'Recovery work',
                'status': {'name': 'Done'}, 'updated': '2026-10-30', 'description': None}}
        self.knowledge.transport = transport
        availability = {'day': '2026-10-29', 'providers': {'codex': {'work_records': 1}, 'claude': {'work_records': 1}}}
        with patch('teams_assistant.work_activity.WorkActivity.search', return_value=reports), \
                patch('teams_assistant.work_activity.WorkActivity.status', return_value=availability), \
                patch.object(self.knowledge, '_credentials', return_value=('https://example.atlassian.net', {})):
            result, payload = self.call('current_activity', query='DSM yesterday', day='2026-10-29')
        self.assertFalse(result['isError'])
        self.assertEqual([source['id'] for source in payload['sources'][:2]], ['codex-owner', 'claude-owner'])
        linked = [source for source in payload['sources'] if source['origin'] == 'jira']
        self.assertEqual(len(requests), 3)
        self.assertEqual([source['id'] for source in linked], ['jira-ENG-123', 'jira-ENG-124', 'jira-ENG-125'])
        self.assertTrue(all('not proof of owner work' in source['text'] for source in linked))
        self.assertEqual(payload['availability']['day'], '2026-10-29')
        self.assertEqual(payload['availability']['connected']['jira']['state'], 'available')
        self.assertEqual(payload['availability']['providers']['claude']['returned_records'], 1)
        self.assertFalse(any('999' in request or 'OTHER-9' in request for request in requests))

    def test_no_linked_report_does_not_check_connectors_or_inherit_old_availability(self):
        self.knowledge._status['jira'] = {'state': 'available', 'sources': 5}
        with patch('teams_assistant.work_activity.WorkActivity.search', return_value=[]), \
                patch.object(self.knowledge, 'search_connected', side_effect=AssertionError('No linked report')):
            result, payload = self.call('current_activity', query='history')
        self.assertFalse(result['isError'])
        self.assertEqual(payload['sources'], [])
        for name in ('jira', 'confluence', 'datadog'):
            self.assertEqual(payload['availability']['connected'][name]['state'], 'not_requested')


if __name__ == '__main__':
    unittest.main()
