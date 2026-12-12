"""Owned read provenance, concurrent owner edits and held evidence (contract v1)."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'tests')]
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import native_agent as native
import test_teams_assistant_native_guarded as guarded
from test_teams_assistant_native_agent import Runner, final


CONTRACT = ROOT / 'apps/teams-assistant/tool-integrity.contract.json'


def event(tool='search_connected_sources', server='utopia_work', phase='completed', identity='t1', **extra):
    item = {'id': identity, 'type': 'mcp_tool_call', 'tool': tool, **extra}
    if server is not None:
        item['server'] = server
    return {'type': 'item.' + phase, 'item': item}


class ToolIntegrityContractTests(unittest.TestCase):
    def test_pinned_golden_vectors(self):
        raw = CONTRACT.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '5092be21d379f59adce8feb97967b41129c1ce0f44e3cf009a283c50ec07ec40')
        contract = json.loads(raw)
        self.assertEqual(contract['version'], native.TOOL_INTEGRITY_VERSION)
        for vector in contract['tools']:
            with self.subTest(vector=vector):
                self.assertEqual(native.write_capable([native.codex_mcp_identity(vector)]), vector['write_capable'])
        for vector in contract['content_exemptions']:
            evidence = {'complete': vector['complete'], 'all_read_only': not vector['writer']}
            self.assertEqual(native.concurrent_content_exempt(vector, evidence), vector['exempt'])

    def audit(self, *events, terminal=True):
        audit = native.NativeAudit('codex')
        for entry in events:
            audit.feed(entry)
        if terminal:
            audit.feed({'type': 'turn.completed'})
        return audit

    def test_failed_and_started_writes_do_not_become_reads(self):
        for entry in (event('edit_work_file', status='failed', error={'message': 'denied'}),
                      event('edit_work_file', phase='started')):
            audit = self.audit(entry)
            self.assertTrue(native.write_capable(audit.invoked))
            self.assertFalse(native.tool_integrity_evidence(native.NativeRun(0, audit))['all_read_only'])

    def test_identity_cannot_change_even_after_completion(self):
        for phase in ('started', 'completed'):
            audit = self.audit(event(phase=phase), terminal=False)
            with self.assertRaisesRegex(native.NativeAgentError, 'identity changed'):
                audit.feed(event(server='foreign'))

    def test_unknown_operations_and_overlong_identity_fail_closed(self):
        for entry in ({'type': 'item.completed', 'item': {'id': 'x', 'type': 'dynamic_tool_call'}},
                      {'type': 'future.operation'}, event(tool='read_work_file' + 'x' * 130)):
            audit = self.audit(entry)
            self.assertTrue(native.write_capable(audit.invoked))

    def test_incomplete_and_nonzero_runs_cannot_explain_changes(self):
        audit = self.audit(event(), terminal=False)
        self.assertFalse(native.tool_integrity_evidence(native.NativeRun(0, audit))['complete'])
        audit.feed({'type': 'turn.completed'})
        self.assertTrue(native.tool_integrity_evidence(native.NativeRun(0, audit))['all_read_only'])
        self.assertFalse(native.tool_integrity_evidence(native.NativeRun(1, audit))['complete'])

    def test_real_stream_errors_retain_observed_prefix_without_completeness(self):
        for suffix, timeout in (("print('malformed', flush=True)", 5), ('import time; time.sleep(30)', 1)):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as folder:
                code = 'print(' + repr(json.dumps(event())) + ', flush=True); ' + suffix
                with self.assertRaises(native.NativeAgentError) as caught:
                    native._stream_run([sys.executable, '-c', code], input='', cwd=folder,
                                       env={}, timeout=timeout, provider='codex')
                evidence = native.tool_integrity_evidence(None, partial=caught.exception.audit)
                self.assertTrue(evidence['available'])
                self.assertFalse(evidence['complete'])
                self.assertFalse(evidence['all_read_only'])
                self.assertEqual(evidence['invoked_count'], 1)
                self.assertEqual(evidence['kinds'][0]['sha256'], hashlib.sha256(
                    native.codex_mcp_identity(event()['item']).encode()).hexdigest())


SERVER_TOOL = {'type': 'assistant', 'message': {'content': [{'type': 'server_tool_use', 'id': 's1', 'name': 'bash_code_execution', 'input': {}}]}}
UNKNOWN_BLOCK = {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'x'}, {'type': 'local_command', 'id': 'c1'}]}}
UNKNOWN_EVENT = {'type': 'tool_execution', 'tool': 'Bash'}


class ClaudeStreamTests(unittest.TestCase):
    """The Claude audit fails closed like the Codex one: unread operations never make a run read-only."""
    def evidence(self, *events):
        audit = native.NativeAudit('claude')
        for entry in (*events, {'type': 'result', 'subtype': 'success', 'structured_output': {'reply': 'Done.'}}):
            audit.feed(entry)
        return native.tool_integrity_evidence(native.NativeRun(0, audit))

    def test_current_stream_shapes_stay_complete_and_read_only(self):
        evidence = self.evidence(
            {'type': 'system', 'subtype': 'init', 'session_id': 's'}, {'type': 'system', 'subtype': 'hook_response'},
            {'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}},
            {'type': 'stream_event', 'event': {'type': 'content_block_delta'}},
            {'type': 'assistant', 'message': {'content': [{'type': 'thinking', 'thinking': 'x'}, {'type': 'redacted_thinking', 'data': 'x'},
                                                          {'type': 'tool_use', 'id': 'r1', 'name': 'Read', 'input': {'file_path': 'notes.md'}}]}},
            {'type': 'tool_progress', 'tool_use_id': 'r1'},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'r1', 'content': 'ok'}]}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Done.'}]}})
        self.assertEqual((evidence['complete'], evidence['all_read_only']), (True, True))

    def test_unknown_blocks_and_events_are_never_read_only(self):
        loss = {'kind': 'entry_modified', 'repository': '/r', 'name': 'a', 'after': {'kind': 'missing', 'state': '1.D'}}
        for entry in (SERVER_TOOL, UNKNOWN_BLOCK, {'type': 'assistant', 'message': {'content': ['raw']}}, UNKNOWN_EVENT):
            with self.subTest(entry=entry):
                evidence = self.evidence(entry)
                self.assertTrue(evidence['complete'])
                self.assertFalse(evidence['all_read_only'])
                self.assertFalse(native.concurrent_content_exempt(loss, evidence))


class OwnedReadLiveRegressionTests(unittest.TestCase):
    setUp = guarded.GuardedNativeTests.setUp
    agent = guarded.GuardedNativeTests.agent
    audit_records = guarded.GuardedNativeTests.audit_records
    def test_owned_read_with_real_concurrent_edit_sends_checked_answer(self):
        runner = self.mcp_runner(event(), lambda: (self.project / 'notes.md').write_text('owner edit\n'))
        answer, _, metadata = self.agent(runner, 'codex').investigate('Explain the notes', request_id='read-edit', conversational=True)
        self.assertEqual(answer['reply'], 'Here is the explanation.')
        end = self.audit_records()[-1]
        self.assertEqual(end['outcome'], 'completed')
        self.assertTrue(end['tool_audit']['all_read_only'])
        self.assertEqual(end['concurrent_owner_changes'], 2)

    def mcp_runner(self, entry, effect):
        class MCPRunner(Runner):
            def __call__(inner, args, **kwargs):
                effect()
                result = super().__call__(args, **kwargs)
                entries = [json.loads(line) for line in result.stdout.splitlines()]
                result.stdout = '\n'.join(json.dumps(item) for item in [entry, *entries])
                return result
        return MCPRunner(final(status='not_run', reply='Here is the explanation.'), tools=False)

    def test_foreign_read_and_owned_write_keep_hold_and_safe_audit(self):
        for index, entry in enumerate((event(server='foreign'), event('edit_work_file', status='failed'))):
            runner = self.mcp_runner(entry, lambda: (self.project / 'notes.md').write_text('edit ' + str(index)))
            _, _, metadata = self.agent(runner, 'codex').investigate('Explain', request_id='writer-'+str(index), conversational=True)
            self.assertTrue(metadata['held'])
            end = self.audit_records()[-1]
            self.assertEqual(end['outcome'], 'integrity_alarm')
            self.assertTrue(end['tool_audit']['complete'])
            self.assertFalse(end['tool_audit']['all_read_only'])
            self.assertNotIn('arguments', json.dumps(end['tool_audit']))

    def test_protected_ref_or_owner_config_holds_only_a_run_that_could_have_written(self):
        # A complete read-only turn could not have made the change; an attempted owned write keeps the hold.
        for index, effect in enumerate((lambda tag: guarded.git(self.project, 'branch', 'main'),
                                       lambda tag: (self.home / '.claude/CLAUDE.md').write_text('changed configuration ' + tag))):
            for writer, entry in ((True, event('edit_work_file', status='failed')), (False, event())):
                runner = self.mcp_runner(entry, lambda: effect(str(writer)))
                _, _, metadata = self.agent(runner, 'codex').investigate('Explain', request_id='protected-'+str(index)+str(writer), conversational=True)
                self.assertEqual(metadata.get('held', False), writer)
                self.assertEqual(self.audit_records()[-1]['outcome'], 'integrity_alarm' if writer else 'completed')
                if index == 0:
                    guarded.git(self.project, 'branch', '-D', 'main')

    def test_full_sweep_owned_read_allows_clean_and_dirty_regular_owner_edits(self):
        for index in range(2):
            runner = self.mcp_runner(event(), lambda: (self.project / 'notes.md').write_text('owner edit '+str(index)))
            answer, _, metadata = self.agent(runner, 'codex').investigate('Read notes', request_id='full-read-'+str(index))
            self.assertEqual(answer['reply'], 'Here is the explanation.')
            self.assertFalse(metadata.get('held', False))
            self.assertEqual(self.audit_records()[-1]['concurrent_owner_changes'], 1)

    def test_full_sweep_deletion_holds_a_writer_but_not_a_read_only_run(self):
        for writer, entry in ((True, event('edit_work_file', status='failed')), (False, event())):
            runner = self.mcp_runner(entry, lambda: (self.project / 'notes.md').unlink())
            _, _, metadata = self.agent(runner, 'codex').investigate('Read notes', request_id='read-delete-'+str(writer))
            self.assertEqual(metadata.get('held', False), writer)
            self.assertEqual(self.audit_records()[-1]['outcome'], 'integrity_alarm' if writer else 'completed')
            guarded.git(self.project, 'checkout', '--', 'notes.md')

    def test_malformed_runner_persists_prefix_before_hold(self):
        import subprocess
        def malformed(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, json.dumps(event())+'\ninvalid', '')
        _, _, metadata = self.agent(malformed, 'codex').investigate('Read notes', request_id='malformed')
        self.assertTrue(metadata['held'])
        evidence = self.audit_records()[-1]['tool_audit']
        self.assertTrue(evidence['available'])
        self.assertFalse(evidence['complete'])
        self.assertEqual(evidence['invoked_count'], 1)


if __name__ == '__main__':
    unittest.main()
