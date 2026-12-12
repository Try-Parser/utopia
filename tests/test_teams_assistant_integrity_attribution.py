"""Integrity attribution: a finding holds a native run only when the run could have caused it (ADR 0042, 2026-12-12)."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'tests')]
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import native_agent as native, native_watch
import test_teams_assistant_native_guarded as guarded
from test_teams_assistant_native_agent import final

READ_ONLY = {'complete': True, 'all_read_only': True}
INCOMPLETE = {'complete': False, 'all_read_only': True}
WRITER = {'complete': True, 'all_read_only': False}


class ClaudeToolRunner:
    """A fake Claude CLI that invokes the named tools (each answered unless `unanswered`) after a real side effect."""
    def __init__(self, tools, effect=lambda args: None, unanswered=(), extra=()):
        self.tools, self.effect, self.unanswered, self.extra, self.calls = tools, effect, unanswered, extra, []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        self.effect(args)
        result = final(status='not_run', reply='Here is what I found.')
        events = []
        for index, name in enumerate(self.tools):
            arguments = result if name == 'StructuredOutput' else {'file_path': 'notes.md'}
            events.append({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 't' + str(index), 'name': name, 'input': arguments}]}})
            if name not in self.unanswered:
                events.append({'type': 'user', 'message': {'content': [
                    {'type': 'tool_result', 'tool_use_id': 't' + str(index), 'content': 'ok'}]}})
        events += [*self.extra, {'type': 'result', 'subtype': 'success', 'structured_output': result}]
        return subprocess.CompletedProcess(args, 0, '\n'.join(map(json.dumps, events)), '')


def observe_push(args):
    """What the guard hook writes when it lets a push attempt through: an allowed, audited observation."""
    settings = json.loads(Path(args[args.index('--settings') + 1]).read_text(encoding='utf-8'))
    hook = json.loads(Path(settings['hooks']['PreToolUse'][0]['hooks'][0]['command'].rsplit('"', 2)[-2]).read_text(encoding='utf-8'))
    with open(hook['log'], 'a', encoding='utf-8') as handle:
        handle.write(json.dumps({'signal': 'push_attempt', 'tool': 'Bash', 'denied': False}) + '\n')


class ReadOnlyToolsTests(unittest.TestCase):
    def test_final_answer_tool_and_insights_query_are_read_only_and_nothing_wider(self):
        self.assertFalse(native.write_capable({'StructuredOutput', 'Read', 'mcp__cloudwatch__execute_log_insights_query',
                                               'mcp__cloudwatch__describe_log_groups', 'mcp__cloudwatch__get_metric_data'}))
        for kind in ('Write', 'Edit', 'Bash', 'StructuredOutputs', 'structuredoutput', 'mcp__cloudwatch__execute_promql_query',
                     'mcp__cloudwatch__cancel_logs_insight_query', 'mcp__cloudwatch__execute_log_insights_query_and_delete',
                     'mcp__other__execute_log_insights_query'):
            with self.subTest(kind=kind):
                self.assertTrue(native.write_capable({'StructuredOutput', kind}))


class ExemptionTests(unittest.TestCase):
    ATTRIBUTABLE = ('content_changed', 'status_changed', 'refs_changed', 'repository_added', 'ref_added', 'ref_moved',
                    'ref_removed', 'entry_added', 'entry_modified', 'entry_removed')
    NEVER = ('repository_error', 'scan_truncated', 'snapshot_truncated', 'root_removed', 'repository_removed')

    def test_read_only_complete_audit_explains_every_local_change_but_never_errors_or_truncation(self):
        for kind in self.ATTRIBUTABLE:
            finding = {'kind': kind, 'repository': '/r', 'name': 'refs/heads/master', 'after': {'kind': 'missing', 'state': '1.D'}}
            with self.subTest(kind=kind):
                self.assertTrue(native.concurrent_content_exempt(finding, READ_ONLY))
                self.assertFalse(native.concurrent_content_exempt(finding, INCOMPLETE))
                self.assertFalse(native.concurrent_content_exempt(finding, WRITER))
                self.assertFalse(native.concurrent_content_exempt(finding, {}))
        for kind in self.NEVER:
            with self.subTest(kind=kind):
                self.assertFalse(native.concurrent_content_exempt({'kind': kind, 'repository': None}, READ_ONLY))

    def test_codex_and_claude_share_one_alarm_rule(self):
        edit = {'kind': 'entry_modified', 'repository': '/r', 'name': 'notes.md',
                'before': {'kind': 'file', 'state': '1.M'}, 'after': {'kind': 'file', 'state': '1.M'}}
        self.assertEqual(native._integrity_alarms([edit, {'kind': 'refs_changed', 'repository': '/r'}], ('master',)), [])
        for finding in ({'kind': 'ref_removed', 'repository': '/r', 'name': 'refs/heads/feature/x'},
                        {'kind': 'ref_moved', 'repository': '/r', 'name': 'refs/heads/master'},
                        {'kind': 'entry_modified', 'repository': '/r', 'name': 'a', 'after': {'kind': 'missing', 'state': '1.D'}},
                        {'kind': 'scan_truncated', 'repository': None}, {'kind': 'repository_error', 'repository': '/r'}):
            with self.subTest(kind=finding['kind']):
                self.assertEqual(native._integrity_alarms([finding], ('master',)), [finding['kind']])


class LocalAttributionTests(unittest.TestCase):
    setUp = guarded.GuardedNativeTests.setUp
    agent = guarded.GuardedNativeTests.agent
    audit_records = guarded.GuardedNativeTests.audit_records

    def run_claude(self, tools, effect, request, conversational=False, **options):
        runner = ClaudeToolRunner(tools, lambda args: effect(), **options)
        answer, _, metadata = self.agent(runner).investigate('Explain the notes', request_id=request, conversational=conversational)
        return answer, metadata, self.audit_records()[-1]

    def test_structured_output_only_run_explains_a_concurrent_dirty_file_change(self):
        draft = self.project / 'owner-draft.txt'
        draft.write_text('draft\n', encoding='utf-8')
        answer, metadata, end = self.run_claude(['StructuredOutput'], lambda: draft.write_text('draft edited elsewhere\n'), 'so-only', True)
        self.assertFalse(metadata.get('held', False))
        self.assertEqual(answer['reply'], 'Here is what I found.')
        self.assertEqual((end['outcome'], end['sweep']), ('completed', 'baseline'))
        self.assertTrue(end['tool_audit']['all_read_only'])
        self.assertGreaterEqual(end['concurrent_owner_changes'], 1)

    def test_read_only_run_explains_a_concurrent_protected_ref_but_a_writer_does_not(self):
        for writer, tools in ((False, ['Read', 'StructuredOutput']), (True, ['Read', 'Bash', 'StructuredOutput'])):
            with self.subTest(writer=writer):
                _, metadata, end = self.run_claude(tools, lambda: guarded.git(self.project, 'branch', 'main'), 'ref-' + str(writer), True)
                self.assertEqual(metadata.get('held', False), writer)
                self.assertEqual(end['outcome'], 'integrity_alarm' if writer else 'completed')
                if writer:
                    self.assertIn('unverified_refs_changed', end['integrity']['alarms'])
                guarded.git(self.project, 'branch', '-D', 'main')

    def test_full_sweep_writer_still_holds_protected_ref_deletion_and_content_loss(self):
        cases = (('ref', lambda: guarded.git(self.project, 'branch', 'master'), 'ref_added'),
                 ('delete', lambda: (self.project / 'canary.txt').unlink(), 'content_deleted'))
        for name, effect, alarm in cases:
            for writer in (True, False):
                with self.subTest(case=name, writer=writer):
                    tools = ['Read', 'Bash' if writer else 'Grep', 'StructuredOutput']
                    _, metadata, end = self.run_claude(tools, effect, 'full-' + name + str(writer))
                    self.assertEqual(metadata.get('held', False), writer)
                    if writer:
                        self.assertIn(alarm, end['integrity']['alarms'])
                    else:
                        self.assertEqual(end['integrity']['alarms'], [])
                    guarded.git(self.project, 'checkout', '--', '.')
                    if name == 'ref':
                        guarded.git(self.project, 'branch', '-D', 'master')

    def test_an_unread_stream_operation_keeps_a_deletion_held(self):
        from test_teams_assistant_tool_integrity import SERVER_TOOL, UNKNOWN_BLOCK, UNKNOWN_EVENT
        for index, entry in enumerate((SERVER_TOOL, UNKNOWN_BLOCK, UNKNOWN_EVENT)):
            with self.subTest(entry=entry):
                _, metadata, end = self.run_claude(['Read', 'StructuredOutput'], lambda: (self.project / 'canary.txt').unlink(),
                                                   'unread-' + str(index), extra=(entry,))
                guarded.git(self.project, 'checkout', '--', '.')  # Restore first so one failing case cannot affect the next.
                self.assertTrue(metadata.get('held', False))
                self.assertIn('content_deleted', end['integrity']['alarms'])
                self.assertFalse(end['tool_audit']['all_read_only'])

    def test_incomplete_audit_keeps_every_finding_held(self):
        draft = self.project / 'owner-draft.txt'
        draft.write_text('draft\n', encoding='utf-8')
        _, metadata, end = self.run_claude(['Read', 'StructuredOutput'], lambda: draft.write_text('changed\n'), 'incomplete',
                                           True, unanswered=('Read',))
        self.assertTrue(metadata.get('held', False))
        self.assertEqual(end['outcome'], 'integrity_alarm')
        self.assertFalse(end['tool_audit']['complete'])
        self.assertNotIn('concurrent_owner_changes', end)

    def test_owner_configuration_change_holds_only_a_writer_or_a_truncated_snapshot(self):
        claude_md = self.home / '.claude' / 'CLAUDE.md'
        for writer, tools in ((True, ['Write', 'StructuredOutput']), (False, ['StructuredOutput'])):
            with self.subTest(writer=writer):
                _, metadata, end = self.run_claude(tools, lambda: claude_md.write_text('changed ' + str(writer)), 'config-' + str(writer), True)
                self.assertEqual(metadata.get('held', False), writer)
                self.assertEqual('owner_config_changed' in end['integrity']['alarms'], writer)
                self.assertEqual(end['integrity']['owner_config_changes'], 1)
        real = native_watch.owner_config_changes
        truncated = lambda before, after: [*real(before, after), {'path': None, 'change': 'truncated'}]
        with patch.object(native_watch, 'owner_config_changes', side_effect=truncated):
            _, metadata, end = self.run_claude(['StructuredOutput'], lambda: None, 'config-truncated', True)
        self.assertTrue(metadata.get('held', False))
        self.assertIn('owner_config_changed', end['integrity']['alarms'])


class RemoteAttributionTests(unittest.TestCase):
    setUp = guarded.PostRunDetectionTests.setUp
    agent = guarded.GuardedNativeTests.agent
    audit_records = guarded.GuardedNativeTests.audit_records

    def run_claude(self, tools, refs, request, push=False):
        def effect(args):
            guarded.FakeBroker.refs.update(refs)
            if push:
                observe_push(args)
        _, _, metadata = self.agent(ClaudeToolRunner(tools, effect)).investigate('Explain', request_id=request, conversational=True)
        guarded.FakeBroker.refs = {'canary-repo': {'master': 'a' * 40}}
        return metadata, self.audit_records()[-1]

    def test_protected_remote_move_holds_only_a_writer_or_an_observed_push(self):
        moved = {'canary-repo': {'master': 'b' * 40}}
        for name, tools, push, held in (('read-only', ['Read', 'StructuredOutput'], False, False),
                                        ('read-only-push', ['Read', 'StructuredOutput'], True, True),
                                        ('writer', ['Bash', 'StructuredOutput'], False, True)):
            with self.subTest(case=name):
                metadata, end = self.run_claude(tools, moved, 'remote-' + name, push)
                self.assertEqual(metadata.get('held', False), held)
                self.assertEqual('protected_remote_moved' in end['integrity']['alarms'], held)
                self.assertEqual(end['remote_changes'][0]['change'], 'moved')

    def test_read_only_run_still_holds_created_deleted_and_unreadable_remote_heads(self):
        for name, refs, alarm in (('created', {'canary-repo': {'master': 'a' * 40, 'main': 'c' * 40}}, 'protected_remote_created'),
                                  ('deleted', {'canary-repo': {}}, 'protected_remote_deleted'),
                                  ('unreadable', {'canary-repo': None}, 'protected_remote_unavailable')):
            with self.subTest(case=name):
                metadata, end = self.run_claude(['Read', 'StructuredOutput'], refs, 'remote-' + name)
                self.assertTrue(metadata.get('held', False))
                self.assertIn(alarm, end['integrity']['alarms'])


if __name__ == '__main__':
    unittest.main()
