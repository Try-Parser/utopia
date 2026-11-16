"""Stabilization boundaries: safe startup recovery, no duplicate actions and fail-closed replay."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import replay_eval
from teams_assistant.action_state import (ActionSession, discard_native_completion,
                                          release_native_startup, retained_attempt)
from teams_assistant.knowledge import Source
from teams_assistant.native_agent import (NativeAgent, NativeAudit, NativeStartError, _stream_run,
                                          held_message, load_native_completion)
from teams_assistant.provider import BrainUnavailable, LocalAI, NativeWithheld


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.private = Path(temporary.name) / 'actions'
        self.knowledge = type('Knowledge', (), {'action_state': self.private})()

    def reserve(self, request='message'):
        session = ActionSession(self.private, request, mode='native')
        ordinal = session.begin('native', {'provider': 'claude', 'run': 'a' * 24, 'workspace': 'b' * 64})
        return session, ordinal

    def complete(self, audit, request='message', deliveries=()):
        session, ordinal = self.reserve(request)
        record = {'metadata': {'audit': audit, 'deliveries': list(deliveries)}}
        source = Source('native-run-' + 'a' * 24, 'Fixture completion', json.dumps(record), '', 'native')
        session.complete(ordinal, source)

    def test_pre_execution_hold_releases_and_recovers_repeatedly(self):
        ai = LocalAI({})
        for _ in range(3):
            session, ordinal = self.reserve()
            self.assertTrue(session.active)
            session.hold(ordinal, reason='remote_refs_unavailable: remote check failed', not_started=True)
            cached = load_native_completion(self.private, 'message')
            with self.assertRaises(BrainUnavailable):
                ai._native_outcome('Inspect project', (), *cached, owner=False,
                                   knowledge=self.knowledge, request_id='message')
            self.assertEqual(retained_attempt(self.private, 'message', native_only=True), (False, []))

    def test_unproven_startup_label_cannot_release_an_attempt(self):
        session, ordinal = self.reserve()
        session.hold(ordinal, reason='cli_unavailable: installation failed')
        ai = LocalAI({})
        cached = load_native_completion(self.private, 'message')
        with self.assertRaises(NativeWithheld):
            ai._native_outcome('Inspect project', (), *cached, owner=False,
                               knowledge=self.knowledge, request_id='message')
        self.assertFalse(release_native_startup(self.private, 'message'))
        self.assertFalse(ActionSession(self.private, 'message', mode='native').active)

    def test_startup_release_refuses_mixed_pending_or_completed_actions(self):
        for state in ('pending', 'completed'):
            with self.subTest(state=state):
                request = 'mixed-' + state
                session, ordinal = self.reserve(request)
                other = session.begin('edit', {'target': 'a' * 64, 'before': 'b' * 64, 'after': 'c' * 64})
                if state == 'completed':
                    session.complete(other, Source('action-edit-' + 'a' * 24, 'Fixture edit', 'Edited notes', '', 'action'))
                session.hold(ordinal, reason='remote_refs_unavailable: remote check failed', not_started=True)
                self.assertFalse(release_native_startup(self.private, request))

    def test_direct_or_failed_write_invocations_prevent_completed_reruns(self):
        for tool in ('Bash', 'mcp__atlassian__addCommentToJiraIssue', 'command_execution', 'Write'):
            with self.subTest(tool=tool):
                request = 'write-' + tool
                self.complete({'invoked_tools': [tool], 'tool_counts': {}, 'successful_tools': 0, 'complete': True}, request)
                self.assertFalse(discard_native_completion(self.private, request))

    def test_missing_historical_invocations_fail_closed(self):
        self.complete({'tool_counts': {}})
        self.assertFalse(discard_native_completion(self.private, 'message'))

    def test_incomplete_historical_read_audit_cannot_release(self):
        self.complete({'invoked_tools': ['Read']})
        self.assertFalse(discard_native_completion(self.private, 'message'))

    def test_explicit_read_only_completion_may_rerun_once(self):
        self.complete({'invoked_tools': ['Read'], 'tool_counts': {'Read': 1}, 'complete': True})
        self.assertTrue(discard_native_completion(self.private, 'message'))
        self.complete({'invoked_tools': []})
        self.assertFalse(discard_native_completion(self.private, 'message'))

    def test_a_failed_tool_is_in_the_persisted_invocation_summary(self):
        audit = NativeAudit('claude')
        audit.feed({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'one', 'name': 'Bash', 'input': {'command': 'fixture command'}}]}})
        audit.feed({'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'one', 'is_error': True, 'content': 'failed after an unknown outcome'}]}})
        self.assertEqual(audit.summary()['invoked_tools'], ['Bash'])
        self.assertEqual(audit.summary()['successful_tools'], 0)

    def test_production_claude_reaches_guarded_execution_without_a_new_account(self):
        config={'reply_behavior':{'native_workspace':str(self.private.parent)}}
        agent = NativeAgent(config, 'claude', ['/fixture/cli'], self.private)
        result=({'decision':'general','reply':'Hello.','source_ids':[]},[],{'held':False})
        with patch.object(agent, '_guarded_run',return_value=result) as run:
            actual=agent.investigate('Inspect the project',request_id='message',
                requester={'id':'fixture-owner','name':'Owner','url':None,'owner':True})
        run.assert_called_once()
        self.assertEqual(actual,result)
        self.assertFalse((self.private / 'actions.sqlite3').exists())

    def test_missing_executable_has_trusted_no_process_started_evidence(self):
        with self.assertRaises(NativeStartError):
            _stream_run([str(self.private.parent / 'missing-cli')], input='offline fixture',
                        cwd=str(self.private.parent), env={}, timeout=5, provider='claude')

    def test_owner_failure_text_never_asserts_absence_of_side_effects(self):
        text = held_message('timeout', 'a time limit was reached')
        self.assertIn('earlier actions may have run', text)
        self.assertNotIn('nothing was changed', text)
        self.assertNotIn('try again', text)


class ReplayBoundaryTests(unittest.TestCase):
    case = {'id': 'X', 'pattern': 'A', 'sender': 'lead', 'question': 'hello', 'expect': {}}
    outcome = {'replies': ['Hello'], 'reactions': [], 'writes': [], 'state': 'sent', 'error': '', 'seconds': 0}

    def test_production_replay_factory_cannot_construct_a_native_ai(self):
        with patch('teams_assistant.provider.LocalAI') as ai:
            with self.assertRaises(replay_eval.ReplayIsolationError):
                replay_eval.default_ai({'reply_behavior': {'native_execution': True}}, None)
        ai.assert_not_called()

    def test_unavailable_required_judgment_fails_the_case(self):
        results, _ = replay_eval.evaluate([self.case], {}, run=lambda *a, **k: self.outcome,
                                          judge_call=lambda *a: (None, 'missing judge'))
        self.assertEqual(results[0]['status'], 'fail')
        self.assertFalse(results[0]['judge_passed'])

    def test_judge_requires_boolean_verdict_and_successful_exit_without_tools(self):
        for verdict, code in (({'pass': 'false', 'reason': 'bad type'}, 0),
                              ({'pass': True, 'reason': 'claimed success'}, 1)):
            with self.subTest(verdict=verdict, code=code):
                output = json.dumps({'result': json.dumps(verdict)})
                with patch('replay_eval.subprocess.run', return_value=subprocess.CompletedProcess([], code, output, '')) as run:
                    accepted, _ = replay_eval.judge(self.case, self.outcome, command=['offline-judge'])
                self.assertIsNone(accepted)
                args = run.call_args.args[0]
                self.assertEqual(args[args.index('--tools') + 1], '')
                self.assertIn('--strict-mcp-config', args)
                self.assertIn('--no-chrome', args)

    def test_failed_harness_never_launches_the_judge(self):
        def failed(*args, **kwargs):
            raise replay_eval.ReplayIsolationError('no isolated execution boundary')
        with patch('replay_eval.judge') as judge:
            results, _ = replay_eval.evaluate([self.case], {}, run=failed, judge_call=judge)
        judge.assert_not_called()
        self.assertEqual(results[0]['status'], 'fail')

    def test_native_required_case_is_exercised_on_the_single_path(self):
        ran = []
        def run(case, config, **kwargs):
            ran.append(case['id'])
            return self.outcome
        results, _ = replay_eval.evaluate([{**self.case, 'requires': 'native'}], {}, run=run, use_judge=False)
        self.assertEqual(ran, ['X'])
        self.assertEqual(results[0]['status'], 'pass')

    def test_empty_selection_and_nonpositive_cost_cap_cannot_pass_cli(self):
        for flags in (['--subset', 'missing-case'], ['--cost-cap', '0'], ['--cost-cap', 'nan']):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    replay_eval.main(['--config', 'not-opened.json', *flags])
                self.assertNotEqual(raised.exception.code, 0)

    def test_skipped_cases_and_failing_baseline_cases_cannot_pass_cli(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / 'config.json'
            config.write_text('{}', encoding='utf-8')
            baseline = Path(temporary) / 'baseline.json'
            baseline.write_text('{"results": []}', encoding='utf-8')
            for status in ('skipped', 'fail'):
                with self.subTest(status=status), patch('replay_eval.evaluate', return_value=([
                        {'id': 'A1', 'pattern': 'A', 'status': status, 'reason': 'fixture'}], replay_eval.CostMeter())), \
                        patch('teams_assistant.replay_runtime.ToolFreeClient') as client, \
                        patch('replay_eval.calibrate_grader',return_value={'status':'passed','results':[]}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    client.return_value.model='fixture-model'
                    client.return_value.proof={}
                    self.assertEqual(replay_eval.main(['--config', str(config), '--baseline', str(baseline)]), 1)

    def test_deployment_requires_current_source_complete_suite_and_judging(self):
        cases = json.loads(replay_eval.CASES.read_text(encoding='utf-8'))['cases']
        report = {'source_sha256': replay_eval.source_digest(), 'isolation': 'enforced',
                  'results': [{'id': case['id'], 'status': 'pass', 'judge_passed': True} for case in cases]}
        self.assertTrue(replay_eval.deployment_failures(report))  # Legacy superficial pass rows cannot authorize rollout.
        for changes in ({'source_sha256': 'old'}, {'results': report['results'][:-1]}, {'isolation': 'unavailable'},
                        {'results': [{**row, 'judge_passed': False} for row in report['results']]}):
            with self.subTest(changes=changes):
                self.assertTrue(replay_eval.deployment_failures({**report, **changes}))


if __name__ == '__main__':
    unittest.main()
