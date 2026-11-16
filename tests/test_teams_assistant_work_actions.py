"""Real local fixture edits and fake Docker CLI boundaries; no host commands."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.work_actions import ActionError, WorkspaceActions, recover_owned_checks
from teams_assistant.action_state import ActionSession, ActionStateError
from teams_assistant import action_state


class WorkActionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / 'project'
        self.root.mkdir()
        self.file = self.root / 'logic.py'
        self.file.write_text('def answer():\n    return 41\n', encoding='utf-8')
        self.tests = self.root / 'tests'
        self.tests.mkdir()
        (self.tests / 'test_logic.py').write_text('import unittest\nclass Logic(unittest.TestCase):\n    def test_value(self): self.assertEqual(1, 1)\n', encoding='utf-8')
        self.config = {'reply_behavior': {'code_edits': True, 'project_checks': True,
                                         'work_folders': [str(self.root)]}}
        self.serial = 0

    def actions(self, config=None, **options):
        self.serial += 1
        session = options.pop('session', None) or ActionSession(self.base / 'private', 'fixture-request-' + str(self.serial))
        return WorkspaceActions(self.config if config is None else config, session=session, **options)

    def edit(self, actions=None, **changes):
        values = {'workspace_root': self.root, 'path': 'logic.py',
                  'expected_sha256': hashlib.sha256(self.file.read_bytes()).hexdigest(),
                  'old_text': 'return 41', 'new_text': 'return 42'}
        values.update(changes)
        return (actions or self.actions()).edit(**values)

    def test_existing_file_edit_is_exact_and_receipt_does_not_include_contents(self):
        receipt = self.edit()
        self.assertEqual(self.file.read_text(), 'def answer():\n    return 42\n')
        self.assertIn(hashlib.sha256(self.file.read_bytes()).hexdigest(), receipt.text)
        self.assertNotIn('def answer', repr(receipt))
        self.assertNotIn(str(self.root), repr(receipt))
        self.assertIn('not mean committed, tested, merged or deployed', receipt.text)
        self.assertEqual(list(self.root.glob('.utopia-edit-*')), [])

    def test_actions_default_off_and_only_exact_true_grants_permission(self):
        for value in (None, False, 1, 'true'):
            config = {'reply_behavior': {'work_folders': [str(self.root)]}}
            if value is not None:
                config['reply_behavior']['code_edits'] = value
                config['reply_behavior']['project_checks'] = value
            actions = WorkspaceActions(config, runner=lambda *args, **kwargs: self.fail('must not execute'))
            before = self.file.read_bytes()
            with self.assertRaises(ActionError): self.edit(actions)
            with self.assertRaises(ActionError): actions.run_checks(self.root)
            self.assertEqual(before, self.file.read_bytes())

    def test_discovered_or_repository_roots_do_not_grant_action_authority(self):
        config = {'repositories': [{'root': str(self.root)}],
                  'reply_behavior': {'code_edits': True, 'project_checks': True}}
        with self.assertRaises(ActionError): self.edit(self.actions(config))
        outside = self.base / 'other'
        outside.mkdir()
        with self.assertRaises(ActionError): self.edit(workspace_root=outside)

    def test_stale_hash_and_nonunique_replacement_leave_file_unchanged(self):
        before = self.file.read_bytes()
        for change in ({'expected_sha256': '0' * 64}, {'old_text': 'not present'},
                       {'old_text': ' '}, {'old_text': ''}, {'new_text': 'return 41'}):
            with self.subTest(change=change):
                with self.assertRaises(ActionError): self.edit(**change)
                self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(list(self.root.glob('.utopia-edit-*')), [])

    def test_traversal_hidden_agent_build_and_security_files_are_denied(self):
        for relative in ('../logic.py', 'src/../logic.py', '/logic.py', 'src\\logic.py',
                         '.hidden.py', 'src//logic.py', 'AGENTS.md', 'package.json',
                         'src/auth.py', 'security/check.py', 'scripts/teams_assistant/engine.py'):
            with self.subTest(relative=relative):
                with self.assertRaises(ActionError): self.edit(path=relative)

    def test_symlinks_and_hardlinks_are_never_edited(self):
        linked = self.root / 'linked.py'
        linked.symlink_to(self.file)
        hard = self.root / 'hard.py'
        os.link(self.file, hard)
        before = self.file.read_bytes()
        for relative in ('linked.py', 'hard.py', 'logic.py'):
            with self.assertRaises(ActionError): self.edit(path=relative)
        self.assertEqual(before, self.file.read_bytes())
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'target.py').write_text('return 41')
        directory = self.root / 'redirect'
        directory.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ActionError): self.edit(path='redirect/target.py')
        with self.assertRaises(ActionError): self.edit(workspace_root=directory, path='target.py')

    def test_sensitive_original_or_replacement_never_writes(self):
        before = self.file.read_bytes()
        with self.assertRaises(ActionError): self.edit(new_text='api_key = "SENSITIVE_CANARY"')
        self.assertEqual(before, self.file.read_bytes())
        self.file.write_text('api_key = "SENSITIVE_CANARY"\nreturn 41\n')
        before = self.file.read_bytes()
        with self.assertRaises(ActionError): self.edit()
        self.assertEqual(before, self.file.read_bytes())

    def test_copy_excludes_sensitive_linked_and_binary_material_and_mounts_only_snapshot(self):
        (self.root / '.env').write_text('PRIVATE_ENV_CANARY')
        (self.root / 'notes.txt').write_text('api_key = "PRIVATE_SOURCE_CANARY"')
        (self.root / 'binary.txt').write_bytes(b'\0BINARY_CANARY')
        (self.root / 'redirect.py').symlink_to(self.file)
        calls = []
        def runner(command, *, env, timeout):
            calls.append(command)
            self.assertNotIn('PRIVATE_ENV_CANARY', repr(env))
            self.assertNotIn('OPENAI_API_KEY', env)
            self.assertNotIn('DOCKER_HOST', env)
            self.assertNotIn('HTTP_PROXY', env)
            self.assertLessEqual(timeout, 60)
            if 'run' in command:
                mount = command[command.index('--mount') + 1]
                copied = Path(mount.split('source=', 1)[1].split(',target=', 1)[0])
                self.assertNotEqual(copied, self.root)
                self.assertEqual(sorted(p.relative_to(copied).as_posix() for p in copied.rglob('*') if p.is_file()),
                                 ['logic.py', 'tests/test_logic.py'])
                self.assertEqual(command[-7:], ['ai-department-tooling', 'python', '-m', 'unittest', 'discover', '-s', 'tests'])
                for flag, value in (('--network', 'none'), ('--user', '65534:65534'), ('--cap-drop', 'ALL'),
                                    ('--security-opt', 'no-new-privileges'), ('--pids-limit', '128')):
                    self.assertEqual(command[command.index(flag) + 1], value)
                self.assertIn('--read-only', command)
                self.assertIn('--pull=never', command)
                self.assertIn('readonly', mount)
                self.assertNotIn('docker.sock', mount)
            return 0
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'PRIVATE_ENV_CANARY', 'DOCKER_HOST': 'tcp://bad.invalid',
                                     'HTTP_PROXY': 'http://bad.invalid'}):
            result = self.actions(runner=runner).run_checks(self.root)
        self.assertEqual(len(calls), 2)
        name = calls[0][calls[0].index('--name') + 1]
        self.assertEqual(calls[1][-3:], ['rm', '-f', name])
        self.assertIn('exited with code 0', result.text)
        self.assertIn('not the complete project development environment', result.text)
        self.assertNotIn('CANARY', repr(result))

    def test_failed_or_timed_out_checks_always_remove_exact_owned_container(self):
        for outcome in (1, subprocess.TimeoutExpired('fixture', 60), OSError('private text')):
            calls = []
            def runner(command, **kwargs):
                calls.append(command)
                if 'run' in command and isinstance(outcome, Exception): raise outcome
                return outcome if 'run' in command else 0
            actions = self.actions(runner=runner)
            if isinstance(outcome, Exception):
                with self.assertRaises(ActionError) as caught: actions.run_checks(self.root)
                self.assertNotIn('private', str(caught.exception))
            else:
                self.assertIn('exited with code 1', actions.run_checks(self.root).text)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1], calls[0][calls[0].index('--name') + 1])

    def test_cleanup_failure_is_visible_instead_of_claiming_success(self):
        actions = self.actions(runner=lambda command, **kwargs: 0 if 'run' in command else 1)
        with self.assertRaisesRegex(ActionError, 'cleanup could not be confirmed'):
            actions.run_checks(self.root)

    def test_missing_python_tests_does_not_execute_docker(self):
        (self.tests / 'test_logic.py').unlink()
        actions = self.actions(runner=lambda *args, **kwargs: self.fail('must not execute'))
        with self.assertRaisesRegex(ActionError, 'No supported Python unittest'):
            actions.run_checks(self.root)

    def test_no_arbitrary_command_argument_is_accepted(self):
        with self.assertRaises(TypeError): WorkspaceActions(self.config).run_checks(self.root, ['sh', '-c', 'anything'])

    def test_enabled_actions_require_fresh_durable_request_identity(self):
        with self.assertRaisesRegex(ActionError, 'durable incoming-message'):
            self.edit(WorkspaceActions(self.config))
        with self.assertRaisesRegex(ActionError, 'durable incoming-message'):
            WorkspaceActions(self.config).run_checks(self.root)

    def test_retry_restores_edit_receipt_without_incrementing_again(self):
        session = ActionSession(self.base / 'private', 'same-incoming-message')
        receipt = self.edit(self.actions(session=session))
        retried = ActionSession(self.base / 'private', 'same-incoming-message')
        self.assertFalse(retried.active)
        self.assertEqual(retried.receipts, [receipt])
        self.assertEqual(retried.status()['completed'], 1)
        with self.assertRaisesRegex(ActionError, 'replay is held'):
            self.edit(self.actions(session=retried), old_text='return 42', new_text='return 43')
        self.assertIn('return 42', self.file.read_text())

    def test_interrupted_edit_receipt_remains_pending_and_is_never_replayed(self):
        session = ActionSession(self.base / 'private', 'interrupted-edit')
        with patch.object(session, 'complete', side_effect=ActionStateError('fixture interruption')):
            with self.assertRaises(ActionStateError): self.edit(self.actions(session=session))
        self.assertIn('return 42', self.file.read_text())
        retried = ActionSession(self.base / 'private', 'interrupted-edit')
        self.assertEqual(retried.status()['pending'], 1)
        self.assertEqual(retried.receipts, [])
        with self.assertRaises(ActionError):
            self.edit(self.actions(session=retried), old_text='return 42', new_text='return 43')

    def test_all_running_application_entrypoints_and_helpers_are_protected(self):
        trusted_root = Path(__file__).resolve().parents[1]
        config = {'reply_behavior': {'code_edits': True, 'work_folders': [str(trusted_root.parent)]}}
        for relative in ('scripts/teams_reply.py', 'scripts/teams_desktop.py', 'scripts/agent_world_providers.py',
                         'tests/test_teams_assistant_work_actions.py'):
            with self.subTest(relative=relative):
                target = trusted_root / relative
                before = target.read_bytes()
                with self.assertRaises(ActionError) as caught:
                    self.actions(config).edit(trusted_root, relative, '0' * 64, 'old', 'new')
                self.assertIn(str(caught.exception), {
                    'The running assistant source and installation are not editable through Teams.',
                    'Build, agent and security-boundary files are not editable here.',
                })
                self.assertEqual(target.read_bytes(), before)

    def test_check_marker_is_durable_before_launch_and_already_removed_is_confirmed(self):
        session = ActionSession(self.base / 'private', 'check-with-auto-remove')
        calls = []
        def runner(command, **options):
            calls.append(command)
            if 'run' in command:
                self.assertIn('--rm', command)
                self.assertEqual(session.status()['pending'], 1)
                return 0
            if 'rm' in command: return 1
            self.assertEqual(command[-2:], ['--format', '{{.Names}}'])
            return subprocess.CompletedProcess(command, 0, b'')
        receipt = self.actions(session=session, runner=runner).run_checks(self.root)
        self.assertEqual(len(calls), 3)
        name = calls[0][calls[0].index('--name') + 1]
        self.assertIn('name=^/' + name + '$', calls[2])
        self.assertEqual(session.receipts, [receipt])
        self.assertEqual(session.status()['pending'], 0)

    def test_startup_recovery_only_removes_durable_exact_owned_name(self):
        session = ActionSession(self.base / 'private', 'crashed-check')
        name = 'utopia-check-' + 'a' * 24
        session.begin('check', {'name': name, 'endpoint': 'unix:///var/run/docker.sock'})
        calls = []
        def runner(command, **options):
            calls.append(command)
            return 0
        self.assertEqual(recover_owned_checks(self.base / 'private', runner=runner), {'recovered': 1, 'pending': 0})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-3:], ['rm', '-f', name])
        self.assertEqual(session.status()['failed'], 1)
        self.assertFalse(ActionSession(self.base / 'private', 'crashed-check').active)

    def test_unavailable_cleanup_is_retained_for_next_startup(self):
        session = ActionSession(self.base / 'private', 'unavailable-check')
        session.begin('check', {'name': 'utopia-check-' + 'b' * 24, 'endpoint': 'unix:///var/run/docker.sock'})
        result = recover_owned_checks(self.base / 'private', runner=lambda command, **options: 1)
        self.assertEqual(result, {'recovered': 0, 'pending': 1})
        self.assertEqual(session.status()['pending'], 1)

    def test_later_message_cannot_launch_until_earlier_owned_container_is_reconciled(self):
        first = ActionSession(self.base / 'private', 'first-check-message')
        first_calls = []
        def unavailable(command, **options):
            first_calls.append(command)
            return 0 if 'run' in command else 1
        with self.assertRaisesRegex(ActionError, 'cleanup could not be confirmed'):
            self.actions(session=first, runner=unavailable).run_checks(self.root)
        launched = [command for command in first_calls if 'run' in command]
        self.assertEqual(len(launched), 1)
        old_name = launched[0][launched[0].index('--name') + 1]
        self.assertEqual(first.status()['held'], 1)

        second = ActionSession(self.base / 'private', 'second-check-message')
        blocked_calls = []
        def still_unavailable(command, **options):
            blocked_calls.append(command)
            self.assertNotIn('run', command)
            return 1
        with self.assertRaisesRegex(ActionError, 'earlier owned check container'):
            self.actions(session=second, runner=still_unavailable).run_checks(self.root)
        self.assertEqual(blocked_calls[0][-3:], ['rm', '-f', old_name])
        self.assertEqual(second.status()['pending'], 0)
        self.assertEqual(first.status()['held'], 1)

        third = ActionSession(self.base / 'private', 'third-check-message')
        recovered_calls = []
        def available(command, **options):
            recovered_calls.append(command)
            return 0
        receipt = self.actions(session=third, runner=available).run_checks(self.root)
        self.assertEqual(recovered_calls[0][-3:], ['rm', '-f', old_name])
        new_runs = [command for command in recovered_calls if 'run' in command]
        self.assertEqual(len(new_runs), 1)
        new_name = new_runs[0][new_runs[0].index('--name') + 1]
        self.assertNotEqual(new_name, old_name)
        self.assertEqual(recovered_calls[-1][-3:], ['rm', '-f', new_name])
        self.assertEqual(first.status()['failed'], 1)
        self.assertEqual(third.status()['pending'], 0)
        self.assertEqual(third.receipts, [receipt])

    def test_action_metadata_limits_and_unsafe_private_state_fail_closed(self):
        session = ActionSession(self.base / 'private', 'bounded-request')
        for number in range(24):
            session.begin('edit', {'target': 'a' * 64, 'before': 'b' * 64, 'after': 'c' * 64})
        with self.assertRaises(ActionStateError):
            session.begin('edit', {'target': 'a' * 64, 'before': 'b' * 64, 'after': 'c' * 64})
        with self.assertRaises(ActionStateError):
            session.begin('check', {'name': 'unrelated-container', 'endpoint': 'unix:///var/run/docker.sock'})
        linked = self.base / 'linked-private'
        linked.symlink_to(self.base / 'private', target_is_directory=True)
        with self.assertRaises(ActionStateError): ActionSession(linked, 'different')

    def test_ledger_admission_limit_never_blocks_receipt_reads_or_exact_recovery(self):
        completed = ActionSession(self.base / 'private', 'completed-before-limit')
        receipt = self.edit(self.actions(session=completed))
        unfinished = ActionSession(self.base / 'private', 'pending-before-limit')
        unfinished.begin('check', {'name': 'utopia-check-' + 'c' * 24, 'endpoint': 'unix:///var/run/docker.sock'})
        with patch.object(action_state, 'MAX_LEDGER_BYTES', 1):
            repeated = ActionSession(self.base / 'private', 'completed-before-limit')
            self.assertFalse(repeated.active)
            self.assertEqual(repeated.receipts, [receipt])
            with self.assertRaises(ActionStateError): ActionSession(self.base / 'private', 'brand-new-at-limit')
            with self.assertRaises(ActionStateError):
                unfinished.begin('edit', {'target': 'a' * 64, 'before': 'b' * 64, 'after': 'c' * 64})
            self.assertEqual(recover_owned_checks(self.base / 'private', runner=lambda *args, **options: 0),
                             {'recovered': 1, 'pending': 0})
            self.assertEqual(unfinished.status()['failed'], 1)


if __name__ == '__main__':
    unittest.main()
