"""Native adapter fixtures: no installed model, authentication or real staging call."""
import base64
import json
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.action_state import ActionSession, completed_receipts
from teams_assistant.conversation import ImageInput
from teams_assistant.provider import ProviderError
from teams_assistant.native_agent import NativeAgent, NativeAgentError, NativeAudit, _stream_run, load_native_completion


def final(status='passed', decision='answer', reply='The staging assertion passed.'):
    return {'decision': decision, 'reply': reply,
        'verification': {'status': status, 'environment': 'staging-example' if status != 'not_run' else '',
            'checks': [{'name': 'Expected feature value', 'status': 'failed' if status == 'failed' else 'passed',
                        'evidence': 'Expected value and observed value were compared by the staging test.'}] if status != 'not_run' else []},
        'learning_notes': [{'content': 'The project has a staging verification suite; recheck its current configuration.', 'project': 'Example'}] if decision == 'answer' else []}


class Runner:
    def __init__(self, result=None, command='python -m pytest tests/test_staging.py', code=0, tools=True, output=None):
        self.result = result or final()
        self.command = command
        self.code = code
        self.tools = tools
        self.output = output if output is not None else ('1 failed in 0.01s' if code else '1 passed in 0.01s')
        self.calls = []
        self.image_paths = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if kwargs['provider'] == 'codex':
            self.schema = json.loads(Path(args[args.index('--output-schema') + 1]).read_text())
            self.image_paths = [Path(args[i + 1]) for i, value in enumerate(args) if value == '--image']
            assert all(path.is_file() for path in self.image_paths)
            events = ([{'type': 'item.started', 'item': {'id': 'test1', 'type': 'command_execution', 'command': self.command}},
                       {'type': 'item.completed', 'item': {'id': 'test1', 'type': 'command_execution', 'command': self.command, 'exit_code': self.code,
                          'aggregated_output': 'PRIVATE_OUTPUT_CANARY\n' + self.output}}] if self.tools else [])
            events += [{'type': 'item.completed', 'item': {'id': 'final', 'type': 'agent_message', 'text': json.dumps(self.result)}},
                       {'type': 'turn.completed'}]
        else:
            events = ([{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': self.command}}]}},
                       {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'is_error': self.code != 0,
                          'content': 'PRIVATE_OUTPUT_CANARY\n' + self.output}]}}] if self.tools else [])
            events += [{'type': 'result', 'subtype': 'success', 'structured_output': self.result}]
        return subprocess.CompletedProcess(args, 0, '\n'.join(map(json.dumps, events)), 'PRIVATE_STDERR_CANARY')


class OfflineBroker:
    """Delivery broker fixture that never reaches Bitbucket: the listing fails and no remote is read."""
    def __init__(self, private_dir, preferences, remote_resolver=None):
        pass

    def workspace_repositories(self):
        from teams_assistant.native_delivery import DeliveryError
        raise DeliveryError('The Bitbucket repository listing is unavailable.')

    def protected_refs(self, repositories):
        return {name: {} for name in repositories}

    @staticmethod
    def protected_ref_changes(before, after):
        from teams_assistant.native_delivery import DeliveryBroker
        return DeliveryBroker.protected_ref_changes(before, after)


def no_connections(*args, **kwargs):
    """Connection-doctor fixture: nothing to check, no bot-owned MCP servers (never runs claude mcp list)."""
    return {'ok': True, 'connections': []}


def no_overrides(*args, **kwargs):
    return {'mcp_config': {'mcpServers': {}}, 'env': {}, 'servers': []}


def fresh_listing(private, slugs=()):
    """A fresh Bitbucket watch-list cache, so offline fixtures never call the real listing."""
    private.mkdir(parents=True, exist_ok=True)
    (private / 'native-watch-repositories.json').write_text(json.dumps({'fetched_at': time.time(), 'slugs': list(slugs)}), encoding='utf-8')


def passing_self_check(command, probe, *, scratch):
    """Fixture for the mxc self-check; tests of the real check live in the isolation suite."""
    return {'ok': True, 'write_denied': True, 'delete_denied': True, 'scratch_writable': True, 'policy_ok': True, 'reason': 'verified'}


def no_prior_execution(directory, request_id, requester_id=None, **options):
    """Trusted standalone seam for tests of unrelated native mechanics; scope tests use real SQLite."""
    return {'version': 1, 'request_ref': hashlib.sha256(request_id.encode()).hexdigest(),
            'availability': 'standalone', 'read_only': False, 'attempts': []}


class NativeAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base / 'another-repository'
        self.project.mkdir()
        self.private = self.base / 'private'
        fresh_listing(self.private)

    def agent(self, runner, provider='codex', **preferences):
        config = {'reply_behavior': {'native_execution': True, 'native_workspace': str(self.project), 'native_watched_repositories': [],
                                    **preferences}}
        return NativeAgent(config, provider, ['/fixture/' + provider], self.private, runner=runner, self_check=passing_self_check, broker=OfflineBroker,
                           procedures=lambda question, limit, **_: [], home=self.base / 'home', memory_taint=self.base / 'taint.json',
                           connection_check=no_connections, connection_overrides=no_overrides, execution_reader=no_prior_execution)

    def test_native_codex_runs_in_guarded_mxc_scratch_with_owner_config_and_project_context(self):
        runner = Runner()
        with patch.dict(os.environ, {'NATIVE_ENV_FIXTURE': 'retained-setting', 'FIXTURE_API_TOKEN': 'never-forwarded'}):
            answer, sources, metadata = self.agent(runner).investigate('Retest the feature in staging', request_id='m1')
        args, options = runner.calls[0]
        scratch = Path(options['cwd'])
        self.assertTrue(scratch.is_relative_to(self.private))
        self.assertEqual(args[args.index('--cd') + 1], str(scratch))
        self.assertEqual(options['env']['TEMP'], str(scratch / 'tmp'))
        self.assertNotIn('never-forwarded', options['env'].values())
        self.assertNotIn('retained-setting', options['env'].values())
        for forbidden in ('--ignore-user-config', '--ignore-rules', '--strict-config', '--bare', '--tools', '--mcp-config', '--add-dir'):
            self.assertNotIn(forbidden, args)
        self.assertIn('windows.sandbox="mxc"', args)
        self.assertIn('default_permissions="teams_native"', args)
        self.assertTrue(any(value.startswith('permissions.teams_native.filesystem=') for value in args))
        self.assertIn('features.browser_use=false', args)  # Not a browser task: browser and owner-governed features stay off.
        self.assertIn('features.computer_use=false', args)
        self.assertNotIn('features.shell_tool=false', args)
        self.assertIn('permissions.teams_native.network.enabled=true', args)
        self.assertNotIn('--sandbox', args)
        self.assertIn(str(self.project), options['input'])  # Owner files stay readable context.
        self.assertEqual(answer['source_ids'], [])   # Replies carry no evidence markers; the receipt is the run's source.
        self.assertNotIn('[' + sources[0].id + ']', answer['reply'])   # No evidence markers are added to replies.
        self.assertEqual(metadata['verification']['status'], 'passed')
        self.assertEqual(metadata['audit']['successful_tools'], 1)
        self.assertNotIn('PRIVATE_OUTPUT_CANARY', sources[0].text)
        self.assertNotIn('PRIVATE_STDERR_CANARY', sources[0].text)
        self.assertNotIn(str(self.project), sources[0].text)

    def test_completed_attempt_restores_result_without_model_or_new_attempt(self):
        runner = Runner()
        first = self.agent(runner).investigate('Retest staging', request_id='stable-message')
        second = self.agent(runner).investigate('Retest staging', request_id='stable-message')
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(first[0], second[0])
        self.assertTrue(second[2]['restored'])
        self.assertEqual(load_native_completion(self.private, 'stable-message')[0], first[0])
        self.assertIsNone(load_native_completion(self.private, 'unseen-message'))
        self.assertTrue(ActionSession(self.private, 'unseen-message').active)

    def test_readonly_completion_lookup_does_not_create_storage(self):
        absent = self.base / 'not-created'
        self.assertEqual(completed_receipts(absent, 'unknown'), [])
        self.assertIsNone(load_native_completion(absent, 'unknown'))
        self.assertFalse(absent.exists())

    def test_unknown_prior_attempt_is_held_with_visible_reply_and_no_model(self):
        ActionSession(self.private, 'interrupted', mode='native')
        runner = Runner()
        answer, _, metadata = self.agent(runner).investigate('Retest staging', request_id='interrupted')
        self.assertEqual(runner.calls, [])
        self.assertEqual(answer['decision'], 'blocked')  # Held: delivered as-is, never deduplicated away.
        self.assertEqual(metadata['verification']['status'], 'blocked')
        self.assertIn('not repeated automatically', answer['reply'])

    def test_casual_reply_needs_no_tool_or_fabricated_verification(self):
        for decision in ('general', 'banter'):
            with self.subTest(decision=decision):
                runner = Runner(final(status='not_run', decision=decision, reply='Hey paps!'), tools=False)
                answer, _, metadata = self.agent(runner).investigate('Hey', request_id='casual-' + decision)
                self.assertEqual(answer['source_ids'], [])
                self.assertEqual(answer['decision'], decision)
                self.assertEqual(metadata['audit']['completed_tools'], 0)

    def test_native_claude_keeps_own_tools_mcp_and_settings(self):
        runner = Runner()
        answer, _, metadata = self.agent(runner, 'claude').investigate('Retest staging', request_id='claude-fixture')
        args, options = runner.calls[0]
        for forbidden in ('--bare', '--tools', '--mcp-config', '--setting-sources', '--no-chrome', '--dangerously-skip-permissions'):
            self.assertNotIn(forbidden, args)
        self.assertIn('--json-schema', args)
        self.assertIn('--chrome', args)
        self.assertEqual(args[args.index('--permission-mode') + 1], 'acceptEdits')
        self.assertEqual(options['cwd'], str(self.project))
        self.assertEqual(options['provider'], 'claude')
        self.assertEqual(answer['decision'], 'answer')
        self.assertEqual(metadata['audit']['tool_counts'], {'Bash': 1})

    def test_context_and_prior_project_lessons_are_untrusted_and_rechecked(self):
        runner = Runner()
        self.agent(runner).investigate('Retest staging', history=[{'role': 'user', 'content': 'The ticket concerns another repository.'}],
            learned_context=[{'role': 'user', 'content': 'Use the existing staging recipe.'}],
            project_context=[{'content': 'A prior run used a browser test suite.', 'project': 'Example', 'source_id': 'old-run',
                              'observed_at': '2026-01-01', 'kind': 'remembered_native_observation'}], request_id='context-message')
        prompt = runner.calls[0][1]['input']
        self.assertIn('remembered_project_observations', prompt)
        self.assertIn('Remembered observations are not proof of current state', prompt)
        self.assertIn('another repository', prompt)
        self.assertIn('existing staging recipe', prompt)

    def test_images_are_private_temporary_inputs_and_removed(self):
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=')
        runner = Runner()
        self.agent(runner).investigate('Retest the pictured issue on stage1', images=[ImageInput(png, 'image/png')], request_id='image-test')
        self.assertEqual(len(runner.image_paths), 1)
        self.assertTrue(all(not path.exists() for path in runner.image_paths))

    def test_secret_final_output_is_withheld_and_not_durably_completed(self):
        runner = Runner(final(reply='api_key=PRIVATE_NATIVE_OUTPUT_CANARY'))
        answer, sources, metadata = self.agent(runner).investigate('Retest staging', request_id='secret-output')
        self.assertNotIn('PRIVATE_NATIVE_OUTPUT_CANARY', repr((answer, sources, metadata)))
        self.assertEqual(answer['decision'], 'blocked')
        self.assertEqual(completed_receipts(self.private, 'secret-output'), [])

    def test_native_stream_timeout_kills_descendants_and_joins_all_readers(self):
        before = threading.active_count()
        code = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"]); time.sleep(60)'
        started = time.monotonic()
        with self.assertRaisesRegex(NativeAgentError, 'timed out'):
            _stream_run([sys.executable, '-c', code], input='{}', cwd=str(self.project), env=os.environ.copy(), timeout=.3, provider='codex')
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(threading.active_count(), before)

    def test_stream_discards_raw_tool_output_and_stderr(self):
        events = [{'type': 'item.completed', 'item': {'id': 'r1', 'type': 'command_execution', 'command': 'cat README.md',
                   'exit_code': 0, 'aggregated_output': 'RAW_PRIVATE_CANARY'}},
                  {'type': 'item.completed', 'item': {'id': 'a1', 'type': 'agent_message', 'text': json.dumps(final(status='not_run'))}}]
        code = 'import sys;sys.stdin.read();sys.stderr.write("RAW_PRIVATE_CANARY");print(' + repr('\n'.join(map(json.dumps, events))) + ')'
        result = _stream_run([sys.executable, '-c', code], input='{}', cwd=str(self.project), env=os.environ.copy(), timeout=5, provider='codex')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('RAW_PRIVATE_CANARY', repr(result.audit.summary()))
        self.assertFalse(hasattr(result, 'stdout'))

    def test_unfinished_tools_cannot_certify_native_completion(self):
        audit = NativeAudit('codex')
        audit.feed({'type': 'item.started', 'item': {'id': 'pending', 'type': 'command_execution', 'command': 'node tests/verify.cjs'}})
        audit.feed({'type': 'item.completed', 'item': {'id': 'answer', 'type': 'agent_message', 'text': json.dumps(final())}})
        with self.assertRaisesRegex(NativeAgentError, 'unfinished'):
            self.agent(Runner())._validate(audit, 'native-run-' + 'a' * 24)

    def test_completed_native_restore_survives_missing_workspace_and_binds_question_images(self):
        runner = Runner()
        agent = self.agent(runner)
        original = agent.investigate('Retest staging', request_id='restore-offline')
        self.project.rmdir()
        restored = agent.investigate('Retest staging', request_id='restore-offline')
        self.assertEqual(restored[0], original[0])
        self.assertTrue(restored[2]['restored'])
        changed = load_native_completion(self.private, 'restore-offline', 'A changed request')
        self.assertEqual(changed[2]['failure_reason'], 'request_mismatch')
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=')
        changed_image = load_native_completion(self.private, 'restore-offline', 'Retest staging', [ImageInput(png, 'image/png')])
        self.assertEqual(changed_image[2]['failure_reason'], 'request_mismatch')
        self.assertEqual(len(runner.calls), 1)

    def test_native_readonly_lookup_does_not_capture_controlled_attempts(self):
        ActionSession(self.private, 'old-controlled')
        self.assertIsNone(load_native_completion(self.private, 'old-controlled', 'Inspect the project'))
        ActionSession(self.private, 'pending-native', mode='native')
        self.assertTrue(load_native_completion(self.private, 'pending-native', 'Inspect the project')[2]['held'])

    def test_codex_writable_root_is_only_the_removed_job_scratch_not_coordinator_state(self):
        runner = Runner()
        self.agent(runner).investigate('Retest staging', request_id='isolated-ledger')
        args = runner.calls[0][0]
        scratch = Path(args[args.index('--cd') + 1])
        self.assertTrue(scratch.is_relative_to(self.private))
        self.assertNotEqual(scratch, self.private)
        self.assertFalse((self.private / 'actions.sqlite3').is_relative_to(scratch))
        self.assertFalse(scratch.exists())

if __name__ == '__main__':
    unittest.main()
