"""Authenticated held observations: synthetic private ledgers, no live processes/models."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import native_diagnostics as diag, native_watch, native_agent, native_isolation
from teams_assistant.action_state import ActionSession, _database, held_reason, private_identity_key
from teams_assistant.state import Store
import test_teams_assistant_native_guarded as guarded
import test_teams_assistant_work_browser as browser_fixtures


RUN = 'a' * 24
EXECUTION = {'result_available': True, 'returncode': 0, 'audit_available': True, 'audit_complete': True,
             'completed_tools': 3, 'successful_tools': 2, 'pending_tools': 0, 'events': 8}


def objects():
    return [{'plane': 'local', 'kind': 'entry_modified', 'identity': {'repository': '/owner/project', 'name': 'notes.md'},
             'before': {'kind': 'file', 'size': 10, 'mtime_ns': 1, 'sha256': 'b' * 64},
             'after': {'kind': 'file', 'size': 11, 'mtime_ns': 2, 'sha256': 'c' * 64}},
            {'plane': 'owner_config', 'kind': 'modified', 'identity': {'path': '/owner/.codex/config.toml'},
             'before': {'sha256': 'd' * 64}, 'after': {'sha256': 'e' * 64}}]


def browser(effect=3):
    return {'version': 1, 'calls': 5, 'effect_ordinal': effect, 'uncertain': False, 'cleanup_confirmed': True,
        'owned_tabs_remaining': 0, 'failure_count': 1,
        'failures': [{'operation': 'work_browser_click', 'ordinal': 2, 'effect_state': 'confirmed', 'error_code': 'observation_failed'}],
        'observations': [{'source_id': 'work-browser-' + 'b' * 24, 'url': 'https://stage1.example.test/member?private=value',  # ai-department-allow: internal-host (synthetic approved staging URL; no network)
            'dom_sha256': 'f' * 64, 'ordinal': 4, 'effect_ordinal': 3, 'rendered': True, 'sign_in_visible': False,
            'checks': [{'text': 'Synthetic member reload assertion', 'expected_present': True, 'observed_present': True, 'status': 'passed'}]}]}


class PrivateDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.private = self.root / 'actions'
        self.session = ActionSession(self.private, 'request', mode='native')
        self.ordinal = self.session.begin('native', {'provider': 'codex', 'run': RUN, 'workspace': 'a' * 64})

    def save(self, **options):
        return diag.retain(self.private, 'request', RUN, objects=options.pop('objects', objects()),
                           execution=options.pop('execution', EXECUTION), **options)

    def test_authenticated_private_map_retains_metadata_not_contents_or_shared_secret_hashes(self):
        pointer = self.save()
        self.assertTrue(pointer['available']); self.assertTrue(pointer['complete'])
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertEqual(payload['objects'][0]['identity']['name'], 'notes.md')
        self.assertEqual(payload['objects'][0]['after']['size'], 11)
        self.assertEqual(payload['outcome'], 'held'); self.assertFalse(payload['authority'])
        for value in ('b' * 64, 'c' * 64, 'd' * 64, 'e' * 64, 'notes.md', '/owner'):
            self.assertNotIn(value, json.dumps(pointer))
        for value in ('b' * 64, 'c' * 64, 'd' * 64, 'e' * 64):
            self.assertNotIn(value, json.dumps(payload))

    def test_request_scope_and_profile_keys_bind_identical_metadata_differently(self):
        first = self.save()
        with self.assertRaises(diag.DiagnosticsError): diag.load(self.private, 'different-request', first['ref'])
        other = self.root / 'other'
        session = ActionSession(other, 'request', mode='native')
        session.begin('native', {'provider': 'codex', 'run': RUN, 'workspace': 'a' * 64})
        second = diag.retain(other, 'request', RUN, objects=objects(), execution=EXECUTION)
        self.assertNotEqual(first['ref'], second['ref'])
        self.assertNotEqual(diag.load(self.private, 'request', first['ref'])['objects'][0]['before']['commitment'],
                            diag.load(other, 'request', second['ref'])['objects'][0]['before']['commitment'])

    def test_readback_never_creates_state_and_corrupt_or_truncated_row_refuses(self):
        absent = self.root / 'absent'
        with self.assertRaises(diag.DiagnosticsError): diag.load(absent, 'request', 'a' * 64)
        self.assertFalse(absent.exists())
        pointer = self.save()
        for damaged in ('{', '[]', 'null', '{}'):
            with closing(sqlite3.connect(self.private / 'actions.sqlite3')) as db:
                db.execute('UPDATE native_hold_diagnostics SET payload=? WHERE ref=?', (damaged, pointer['ref'])); db.commit()
            with self.subTest(damaged=damaged), self.assertRaises(diag.DiagnosticsError):
                diag.load(self.private, 'request', pointer['ref'])

    def test_unknown_identity_or_upstream_truncation_is_incomplete_and_keeps_hold(self):
        pointer = self.save(objects=[{'plane': 'local', 'kind': 'scan_truncated', 'identity': {}, 'before': None, 'after': None}], browser=[])
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertFalse(pointer['complete']); self.assertFalse(payload['objects'][0]['identity_complete'])
        self.assertEqual(payload['browser']['code'], 'invalid_browser_evidence')
        self.assertFalse(payload['authority'])

    def test_actual_dirty_baselines_retain_changed_entry_with_unchanged_git_status(self):
        project = guarded.repository(self.root / 'work' / 'project')
        note = project / 'notes.md'
        note.write_text('before dirty contents')
        before = native_isolation.cheap_baseline([project])
        note.write_text('after dirty contents with a different size')
        after = native_isolation.cheap_baseline([project])
        repository = str(project)
        self.assertEqual(before['repositories'][repository]['status_hash'], after['repositories'][repository]['status_hash'])
        findings = native_isolation.baseline_changes(before, after)
        self.assertEqual([item['kind'] for item in findings], ['content_changed'])
        pointer = self.save(objects=native_watch.diagnostic_objects(findings, [], before, after, {}, {}))
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertTrue(pointer['complete'])
        self.assertEqual(len(payload['objects']), 1)
        item = payload['objects'][0]
        self.assertEqual(item['identity'], {'repository': repository, 'name': 'notes.md'})
        self.assertEqual(item['before']['size'], len('before dirty contents'))
        self.assertEqual(item['after']['size'], note.stat().st_size)
        self.assertNotEqual(item['before']['commitment'], item['after']['commitment'])
        self.assertNotIn('dirty contents', json.dumps(payload))

    def test_coarse_content_event_without_its_entry_map_stays_incomplete(self):
        finding = {'kind': 'content_changed', 'repository': '/owner/project', 'name': None, 'before': None, 'after': None}
        pointer = self.save(objects=native_watch.diagnostic_objects([finding], [], {}, {}, {}, {}))
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertFalse(pointer['complete'])
        self.assertFalse(payload['objects'][0]['identity_complete'])
        self.assertIsNone(payload['objects'][0]['identity']['name'])

    def test_actual_broker_error_limit_propagates_total_and_truncation(self):
        from teams_assistant.investigation import Investigation
        from teams_assistant.knowledge import Knowledge
        for count in (16, 17):
            with self.subTest(count=count):
                broker = Investigation(Knowledge({'reply_behavior': {'work_folders': []}}))
                for number in range(count):
                    reply = broker._request({'jsonrpc': '2.0', 'id': number, 'method': 'tools/call',
                        'params': {'name': 'search_work', 'arguments': {}}})
                    self.assertTrue(reply['result']['isError'])
                evidence = broker.tool_error_evidence()
                private = self.root / ('tool-errors-' + str(count))
                session = ActionSession(private, 'request', mode='native')
                ordinal = session.begin('native', {'provider': 'codex', 'run': RUN, 'workspace': 'a' * 64})
                pointer = diag.retain(private, 'request', RUN, objects=objects(), execution=EXECUTION, tool_errors=evidence)
                payload = diag.load(private, 'request', pointer['ref'])
                self.assertEqual(payload['parent_tool_errors']['total'], count)
                self.assertEqual(len(payload['parent_tool_errors']['errors']), 16)
                self.assertEqual(pointer['complete'], count == 16)
                self.assertEqual(pointer['truncated'], count > 16)
                session.hold(ordinal, reason='integrity_alarm: protected change')
                self.assertIn('integrity_alarm', held_reason(private, 'request'))
                self.assertFalse(payload['authority'])

    def test_actual_browser_failure_cap_propagates_upstream_truncation(self):
        from teams_assistant.work_browser import WorkBrowser
        from teams_assistant.work_browser_policy import WorkBrowserError
        for count in (16, 17):
            with self.subTest(count=count):
                chrome = browser_fixtures.FakeChrome()
                owned = WorkBrowser(admission=lambda: None, audit=lambda _: None, transport=lambda: chrome)
                try:
                    for _ in range(count):
                        with self.assertRaises(WorkBrowserError):
                            owned.call('work_browser_open', {'url': 'https://outside.invalid/'})
                finally:
                    evidence = owned.close()
                self.assertEqual(evidence['failure_count'], count)
                self.assertEqual(len(evidence['failures']), 16)
                private = self.root / ('browser-errors-' + str(count))
                session = ActionSession(private, 'request', mode='native')
                session.begin('native', {'provider': 'codex', 'run': RUN, 'workspace': 'a' * 64})
                pointer = diag.retain(private, 'request', RUN, objects=objects(), execution=EXECUTION, browser=evidence)
                payload = diag.load(private, 'request', pointer['ref'])
                self.assertEqual(payload['browser']['failure_count'], count)
                self.assertEqual(len(payload['browser']['failures']), 16)
                self.assertEqual(pointer['complete'], count == 16)
                self.assertEqual(pointer['truncated'], count > 16)
                self.assertEqual(payload['browser']['failures_truncated'], count > 16)
                self.assertFalse(payload['authority'])
                self.assertEqual(set(chrome.pages), {0})

    def test_versioned_contract_pins_limits_and_noncompletion_vectors(self):
        raw = (ROOT / 'apps/teams-assistant/held-diagnostics.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '3f45c627f773ccddbd1b4b77e9a564da911fb3a8d05f27b0f0fe3dda91892b6d')
        contract = json.loads(raw)
        self.assertEqual(contract['version'], diag.VERSION)
        self.assertEqual(contract['limits']['objects'], diag.MAX_OBJECTS)
        self.assertEqual(contract['limits']['record_bytes'], diag.MAX_BYTES)
        self.assertEqual(contract['limits']['browser_failures'], diag.MAX_BROWSER_FAILURES)
        self.assertEqual(len(contract['vectors']), 10)
        self.assertTrue(all(v['held'] and not v['completion'] for v in contract['vectors']))

    def test_observed_fresh_assertions_and_unknown_cli_results_do_not_become_completion(self):
        execution = {key: (False if key in ('result_available', 'audit_available') else None) for key in EXECUTION}
        pointer = self.save(execution=execution, browser=browser(), claim_validated=True)
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertIsNone(payload['execution']['returncode'])
        observation = payload['browser']['observations'][0]
        self.assertTrue(observation['fresh']); self.assertEqual(observation['checks'][0]['status'], 'passed')
        self.assertTrue(payload['browser']['terminal_claim_validated'])
        self.assertEqual(payload['browser']['scope'], 'observations_only_request_held')
        self.assertNotIn('Synthetic member', json.dumps(payload)); self.assertNotIn('private=value', json.dumps(payload))
        self.assertNotIn('f' * 64, json.dumps(payload))
        self.session.hold(self.ordinal, reason='integrity_alarm: protected change')
        self.assertIn('integrity_alarm', held_reason(self.private, 'request'))
        self.assertFalse(ActionSession(self.private, 'request', mode='native').active)

    def test_stale_assertions_remain_stale_and_invalid_browser_does_not_destroy_object_map(self):
        pointer = self.save(browser=browser(effect=4))
        self.assertFalse(diag.load(self.private, 'request', pointer['ref'])['browser']['observations'][0]['fresh'])
        other_run = 'c' * 24
        with _database(self.private) as db, db:
            db.execute('UPDATE actions SET metadata=?', (json.dumps({'run': other_run}),))
        bad = browser(); bad['observations'][0]['checks'][0]['status'] = 'invented'
        pointer = diag.retain(self.private, 'request', other_run, objects=objects(), execution=EXECUTION, browser=bad)
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertFalse(pointer['complete']); self.assertEqual(len(payload['objects']), 2)
        self.assertEqual(payload['browser']['code'], 'invalid_browser_evidence')

    def test_limits_sensitive_identity_and_unknown_error_payload_are_incomplete(self):
        many = objects() * 33
        many[0] = {**many[0], 'identity': {'name': 'sk-proj-' + 'Z' * 50}}
        pointer = self.save(objects=many, tool_errors={'raw_error': 'PRIVATE_RAW_CANARY'})
        payload = diag.load(self.private, 'request', pointer['ref'])
        self.assertFalse(pointer['complete']); self.assertTrue(pointer['truncated'])
        self.assertEqual(len(payload['objects']), diag.MAX_OBJECTS)
        self.assertNotIn('PRIVATE_RAW_CANARY', json.dumps(payload)); self.assertNotIn('Z' * 50, json.dumps(payload))

    def test_no_admitted_run_no_key_creation_and_budget_failure_never_changes_action(self):
        refused = diag.retain(self.private, 'request', 'f' * 24, objects=objects(), execution=EXECUTION)
        self.assertFalse(refused['available']); self.assertIsNone(private_identity_key(self.private))
        with patch.object(diag, 'MAX_RECORDS', 0):
            refused = self.save()
        self.assertFalse(refused['available'])
        with closing(sqlite3.connect(self.private / 'actions.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT state FROM actions').fetchone()[0], 'pending')

    def test_registered_binding_readback_and_partial_binding_fail_closed(self):
        store = Store(self.root / 'registered' / 'delivery.sqlite3'); self.addCleanup(store.close)
        private = self.root / 'registered' / 'actions'
        store.initialize_execution_state(private)
        request_ref = hashlib.sha256(b'registered-request').hexdigest()
        with _database(private) as db, db:
            db.execute('INSERT INTO attempts(request,created,mode) VALUES (?,?,?)', (request_ref, 1, 'native'))
            db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,updated) VALUES (?,?,?,?,?,?)',
                       (request_ref, 1, 'native', 'pending', json.dumps({'run': RUN}), 1))
        pointer = diag.retain(private, 'registered-request', RUN, objects=objects(), execution=EXECUTION)
        self.assertTrue(pointer['available'])
        self.assertFalse(diag.load(private, 'registered-request', pointer['ref'])['authority'])
        from teams_assistant import execution_state
        (private / execution_state.BINDING_FILE).unlink()
        with self.assertRaises(diag.DiagnosticsError): diag.load(private, 'registered-request', pointer['ref'])


class HoldIntegrationTests(unittest.TestCase):
    def setUp(self):
        guarded.GuardedNativeTests.setUp(self)
        guarded.FakeBroker.listed, guarded.FakeBroker.refs, guarded.FakeBroker.updated = [], {}, {}

    agent = guarded.GuardedNativeTests.agent
    audit_records = guarded.GuardedNativeTests.audit_records

    def test_actual_two_repository_content_losses_keep_scoped_identity_and_sizes(self):
        second = guarded.repository(self.project.parent / 'second-repo')
        for repo, size in ((self.project, 1000), (second, 2000)):
            (repo / 'notes.md').write_text('x' * size)
            guarded.git(repo, 'add', '.')
            guarded.git(repo, 'commit', '-q', '-m', 'content loss baseline')
        def shrink(*_):
            (self.project / 'notes.md').write_text('a' * 10)
            (second / 'notes.md').write_text('b' * 20)
        _, _, metadata = self.agent(guarded.SideEffectRunner(shrink)).investigate(
            'Inspect the repository notes', request_id='two-repository-losses')
        self.assertTrue(metadata['held'])
        self.assertEqual(metadata['failure_reason'], 'integrity_alarm')
        payload = diag.load(self.private, 'two-repository-losses', metadata['held_diagnostics']['ref'])
        losses = [item for item in payload['objects'] if item['plane'] == 'content_loss']
        self.assertEqual(len(losses), 2)
        self.assertEqual(len({item['object_ref'] for item in losses}), 2)
        mapped = {item['identity']['repository']: item for item in losses}
        for repo, before, after in ((self.project, 1000, 10), (second, 2000, 20)):
            item = mapped[str(repo)]
            self.assertEqual(item['kind'], 'shrunk')
            self.assertEqual(item['identity']['path'], 'notes.md')
            self.assertTrue(item['identity_complete'])
            self.assertEqual(item['before']['size'], before)
            self.assertEqual(item['after']['size'], after)
        self.assertFalse(payload['authority'])

    def test_real_config_hold_preserves_object_map_and_returncode_without_completion_or_rerun(self):
        runner = guarded.SideEffectRunner(lambda *_: (self.home / '.claude' / 'CLAUDE.md').write_text('changed instruction'))
        answer, _, metadata = self.agent(runner).investigate('Inspect the canary repository notes', request_id='diag-held')
        self.assertTrue(metadata['held']); self.assertEqual(metadata['failure_reason'], 'integrity_alarm')
        pointer = metadata['held_diagnostics']; self.assertTrue(pointer['available'])
        payload = diag.load(self.private, 'diag-held', pointer['ref'])
        self.assertEqual(payload['execution']['returncode'], 0)
        self.assertTrue(any(item['plane'] == 'owner_config' and item['identity'].get('path', '').endswith('CLAUDE.md') for item in payload['objects']))
        self.assertEqual(metadata['verification']['status'], 'blocked')
        self.assertNotIn(str(self.home), json.dumps(metadata))
        self.assertNotIn('changed instruction', json.dumps(payload))
        again = self.agent(runner).investigate('Inspect the canary repository notes', request_id='diag-held')
        self.assertTrue(again[2]['held']); self.assertEqual(len(runner.calls), 1)
        self.assertEqual(self.audit_records()[-1]['outcome'], 'integrity_alarm')

    def test_diagnostic_storage_failure_keeps_original_integrity_hold(self):
        runner = guarded.SideEffectRunner(lambda *_: (self.home / '.claude' / 'CLAUDE.md').write_text('changed instruction'))
        with patch.object(diag.action_state, 'private_identity_key', side_effect=ValueError('PRIVATE_CANARY')):
            answer, _, metadata = self.agent(runner).investigate('Inspect the notes', request_id='diag-unavailable')
        self.assertTrue(metadata['held']); self.assertEqual(metadata['failure_reason'], 'integrity_alarm')
        self.assertFalse(metadata['held_diagnostics']['available'])
        self.assertNotIn('PRIVATE_CANARY', json.dumps(metadata))


class HeldBrowserIntegrationTests(unittest.TestCase):
    def setUp(self):
        browser_fixtures.NativeBridgeTests.setUp(self)
        guarded.FakeBroker.listed, guarded.FakeBroker.refs, guarded.FakeBroker.updated = [], {}, {}

    agent = browser_fixtures.NativeBridgeTests.agent
    call = browser_fixtures.NativeBridgeTests.call

    def test_nonterminal_final_keeps_parent_assertions_without_claiming_terminal_validation(self):
        outer = self
        class Runner(outer.native_fixtures.Runner):
            def __call__(inner, args, **kwargs):
                tab = outer.call('work_browser_open', url=browser_fixtures.URL)['browser']['tab_id']
                outer.call('work_browser_snapshot', tab_id=tab, assertions=[{'text': 'Enabled', 'present': True}])
                inner.result = outer.native_fixtures.final(status='not_run')
                (outer.home / '.claude' / 'CLAUDE.md').write_text('Protected instruction delta')
                return super().__call__(args, **kwargs)
        _, _, metadata = self.agent(Runner(command='cat notes.md')).investigate('Inspect staging browser',
            request_id='nonterminal-held', browser_required=True, tool_server=self.server)
        payload = diag.load(self.private, 'nonterminal-held', metadata['held_diagnostics']['ref'])
        self.assertFalse(payload['browser']['terminal_claim_validated'])
        self.assertTrue(payload['browser']['observations'][0]['fresh'])
        self.assertEqual(metadata['verification']['status'], 'blocked')

    def test_actual_parent_assertion_survives_config_hold_as_observation_never_completion(self):
        outer = self
        class Runner(outer.native_fixtures.Runner):
            def __call__(inner, args, **kwargs):
                tab = outer.call('work_browser_open', url=browser_fixtures.URL)['browser']['tab_id']
                payload = outer.call('work_browser_snapshot', tab_id=tab, assertions=[{'text': 'Enabled', 'present': True}])
                source = payload['sources'][0]['id']
                inner.result = outer.native_fixtures.final(status='passed')
                inner.result['verification']['checks'] = [{'name': 'Synthetic row assertion', 'status': 'passed',
                    'evidence': source + ': Enabled was observed.'}]
                (outer.home / '.claude' / 'CLAUDE.md').write_text('Concurrent protected instruction delta')
                return super().__call__(args, **kwargs)
        runner = Runner(command='cat notes.md')
        answer, _, metadata = self.agent(runner).investigate('Verify staging in the browser',
            request_id='browser-diagnostic-hold', browser_required=True, tool_server=self.server)
        self.assertTrue(metadata['held']); self.assertEqual(metadata['failure_reason'], 'integrity_alarm')
        self.assertEqual(metadata['verification']['status'], 'blocked')
        payload = diag.load(self.private, 'browser-diagnostic-hold', metadata['held_diagnostics']['ref'])
        observation = payload['browser']['observations'][0]
        self.assertTrue(payload['browser']['terminal_claim_validated'])
        self.assertTrue(observation['fresh']); self.assertEqual(observation['checks'][0]['status'], 'passed')
        self.assertTrue(payload['browser']['cleanup_confirmed']); self.assertEqual(payload['browser']['owned_tabs_remaining'], 0)
        self.assertEqual(set(self.chrome.pages), {0})
        self.assertEqual(payload['outcome'], 'held'); self.assertFalse(payload['authority'])
        with closing(sqlite3.connect(self.private / 'actions.sqlite3')) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM actions WHERE state='completed' AND kind='native'").fetchone()[0], 0)
        restored = native_agent.load_native_completion(self.private, 'browser-diagnostic-hold', 'Verify staging in the browser')
        self.assertTrue(restored[2]['held']); self.assertEqual(restored[2]['held_diagnostics'], metadata['held_diagnostics'])
        self.assertEqual(len(runner.calls), 1)


if __name__ == '__main__':
    unittest.main()
