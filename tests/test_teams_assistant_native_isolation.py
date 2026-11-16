"""Guarded native isolation: environment allowlist, sandbox argv/policy, scratch clones and integrity evidence."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import native_isolation
from teams_assistant.native_isolation import (IsolationError, effective_policy, guarded_codex_arguments, integrity_diff,
                                              integrity_snapshot, minimal_environment, sandbox_self_check, sandboxed_command,
                                              scratch_clone)


def git(repo, *args):
    return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',  # ai-department-allow: email — synthetic Git author.
                           *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def make_repo(path):
    path.mkdir(parents=True)
    git(path, 'init', '-q', '-b', 'main')
    (path / '.gitignore').write_text('ignored/\n')
    (path / 'tracked.txt').write_text('tracked\n')
    git(path, 'add', '.')
    git(path, 'commit', '-q', '-m', 'initial')
    return path


def render(root, *, writable=None, network=True, extra='', denies=None):
    writable = [str(root)] if writable is None else writable
    denies = [str(path) for path in native_isolation.credential_paths()] if denies is None else denies
    entries = '<entry access="read"><special>:root</special></entry>' + ''.join(
        '<entry access="write"><path>' + path + '</path></entry>' for path in writable) + ''.join(
        '<entry access="deny" escalatable="false"><path>' + path + '</path></entry>' for path in denies) + extra
    context = ('<environment_context><cwd>' + str(root) + '</cwd><filesystem><workspace_roots><root>' + str(root) +
               '</root></workspace_roots><permission_profile type="managed"><file_system type="restricted">' + entries +
               '</file_system></permission_profile></filesystem></environment_context>')
    permissions = '<permissions instructions>sandbox_mode is workspace-write. Network access is ' + (
        'enabled.' if network else 'restricted.') + '</permissions instructions>'
    return json.dumps([{'type': 'additional_tools', 'tools': []},
                       {'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': permissions}]},
                       {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': context}]}])


class Completed:
    def __init__(self, stdout, returncode=0):
        self.stdout, self.returncode, self.stderr = stdout, returncode, ''


class EnvironmentTests(unittest.TestCase):
    def test_allowlist_keeps_runtime_and_only_the_providers_own_credential(self):
        environ = {'PATH': '/bin', 'HOME': '/home/owner', 'TEMP': '/tmp', 'LANG': 'C.UTF-8', 'OPENAI_API_KEY': 'sk-owner',
                   'ANTHROPIC_API_KEY': 'ak', 'CLAUDE_CODE_OAUTH_TOKEN': 'oauth', 'GIT_DIR': '/owner/.git',
                   'GIT_ASKPASS': '/x', 'SSH_AUTH_SOCK': '/agent', 'BITBUCKET_API_TOKEN': 'b', 'AWS_SECRET_ACCESS_KEY': 'a',
                   'JIRA_TOKEN': 'j', 'RANDOM_SETTING': 'r', 'HTTPS_PROXY': 'http://user:pw@proxy:8080',
                   'HTTP_PROXY': 'http://proxy:8080', 'JAVA_HOME': '/jdk'}
        with patch.dict(os.environ, environ, clear=True):
            codex, claude = minimal_environment('codex'), minimal_environment('claude')
        self.assertEqual(codex['OPENAI_API_KEY'], 'sk-owner')
        self.assertNotIn('ANTHROPIC_API_KEY', codex)
        self.assertNotIn('OPENAI_API_KEY', claude)
        self.assertEqual((claude['ANTHROPIC_API_KEY'], claude['CLAUDE_CODE_OAUTH_TOKEN']), ('ak', 'oauth'))
        for environment in (codex, claude):
            for dropped in ('GIT_DIR', 'GIT_ASKPASS', 'SSH_AUTH_SOCK', 'BITBUCKET_API_TOKEN', 'AWS_SECRET_ACCESS_KEY',
                            'JIRA_TOKEN', 'RANDOM_SETTING', 'HTTPS_PROXY'):
                self.assertNotIn(dropped, environment)
            for kept in ('PATH', 'HOME', 'TEMP', 'LANG', 'HTTP_PROXY', 'JAVA_HOME'):
                self.assertIn(kept, environment)
            self.assertEqual({key: environment[key] for key in ('GIT_TERMINAL_PROMPT', 'GCM_INTERACTIVE', 'NO_COLOR')},
                             {'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never', 'NO_COLOR': '1'})
        self.assertFalse([key for key in codex if key.startswith('GIT_') and key != 'GIT_TERMINAL_PROMPT'])
        with self.assertRaises(IsolationError):
            minimal_environment('gemini')


class ArgumentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.scratch = Path(self.temp.name).resolve() / 'scratch'
        self.scratch.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def config(self, args):
        return [args[index + 1] for index, part in enumerate(args) if part == '-c']

    def test_scratch_is_the_only_writable_root_with_network_and_no_privileged_tools(self):
        args = guarded_codex_arguments(['/bin/codex'], self.scratch, model_args=['--model', 'gpt-x', '-c', 'model_reasoning_effort="low"',
                                                                                  '--output-schema', '/run/schema.json'])
        self.assertEqual(args[:4], ['/bin/codex', '-a', 'never', 'exec'])
        self.assertEqual(args[args.index('--cd') + 1], str(self.scratch))
        self.assertNotIn('--sandbox', args)   # The named permission profile is the policy; Codex rejects mixing the two.
        self.assertEqual(args.count('--cd'), 1)
        self.assertNotIn('--add-dir', args)
        self.assertFalse([part for part in args if 'danger' in part or part in ('--full-auto', '--yolo', '-s', '-C', '--worktree')])
        config = self.config(args)
        profile = 'permissions.' + native_isolation.RUN_PROFILE
        for required in ('default_permissions="' + native_isolation.RUN_PROFILE + '"', profile + '.network.enabled=true',
                         'project_doc_max_bytes=0', 'windows.sandbox="mxc"', 'windows.allow_mxc=true',
                         'mcp_servers={}', 'approval_policy="never"', 'features.computer_use=false', 'features.plugins=false',
                         'shell_environment_policy.ignore_default_excludes=false'):
            self.assertIn(required, config)
        self.assertNotIn('windows.sandbox="unelevated"', config)
        self.assertFalse([value for value in config if value.startswith(('sandbox_mode', 'sandbox_workspace_write'))])
        table = next(value for value in config if value.startswith(profile + '.filesystem={')).split('=', 1)[1]
        self.assertIn('":root"="read"', table)
        self.assertIn(json.dumps(self.scratch.as_posix()) + '="write"', table)
        self.assertEqual(table.count('="write"'), 1)
        for name in ('.git', '.agents', '.codex'):
            self.assertIn(json.dumps((self.scratch / name).as_posix()) + '="read"', table)
        for path in native_isolation.credential_paths():
            self.assertIn(json.dumps(path.as_posix()) + '="deny"', table)
        excludes = json.loads(next(value for value in config if value.startswith('shell_environment_policy.exclude=')).split('=', 1)[1])
        self.assertTrue({'*KEY*', '*TOKEN*', 'GIT_*', 'SSH_AUTH_SOCK'} <= set(excludes))
        self.assertEqual(args[-6:], ['--model', 'gpt-x', '-c', 'model_reasoning_effort="low"', '--output-schema', '/run/schema.json'])

    def test_model_arguments_and_base_cannot_widen_the_sandbox(self):
        for model_args in (['--add-dir', '/owner'], ['-c', 'sandbox_mode="danger-full-access"'], ['--sandbox', 'danger-full-access'],
                           ['-c', 'sandbox_workspace_write.writable_roots=["/owner"]'], ['--dangerously-bypass-approvals-and-sandbox', 'x'],
                           ['--cd', '/owner'], ['--model'], ['--model', '--add-dir'], ['-c', 'windows.sandbox="unelevated"'],
                           ['--profile', 'owner'], ['-c', 'model'], ['-c', 'default_permissions=":danger-full-access"'],
                           ['-c', 'permissions.teams_native.filesystem={}'], ['-c', 'project_doc_max_bytes=32768']):
            with self.subTest(model_args=model_args), self.assertRaises(IsolationError):
                guarded_codex_arguments(['codex'], self.scratch, model_args=model_args)
        for base in ([], ['codex', '--dangerously-bypass-approvals-and-sandbox'], ['codex', '--add-dir'], 'codex', [''], ['codex', 'danger-full-access']):
            with self.subTest(base=base), self.assertRaises(IsolationError):
                guarded_codex_arguments(base, self.scratch)

    def test_scratch_must_be_a_plain_directory_that_contains_no_owner_profile(self):
        with self.assertRaises(IsolationError):
            guarded_codex_arguments(['codex'], Path('relative/scratch'))
        with self.assertRaises(IsolationError):
            guarded_codex_arguments(['codex'], self.scratch / 'missing')
        with self.assertRaises(IsolationError):
            guarded_codex_arguments(['codex'], str(self.scratch))
        with patch.object(Path, 'home', return_value=self.scratch / 'owner-home'):
            with self.assertRaises(IsolationError):
                guarded_codex_arguments(['codex'], self.scratch)
        (self.scratch / '.git').mkdir()
        with self.assertRaises(IsolationError):
            guarded_codex_arguments(['codex'], self.scratch)
        link = Path(self.temp.name) / 'link'
        try:
            link.symlink_to(self.scratch / 'missing-target', target_is_directory=True)
            (self.scratch / 'missing-target').mkdir()
        except OSError:
            self.skipTest('symlinks unavailable')
        with self.assertRaises(IsolationError):
            guarded_codex_arguments(['codex'], link)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        self.scratch, self.probe = base / 'scratch', base / 'owner'
        self.scratch.mkdir()
        self.probe.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_policy_render_uses_exactly_the_exec_overrides(self):
        calls = []
        def runner(args, **options):
            calls.append((args, options))
            return Completed(render(self.scratch, extra='<entry access="read"><path>' + str(self.scratch / '.git') + '</path></entry>'))
        policy = effective_policy(['codex'], self.scratch, runner=runner)
        self.assertTrue(policy['ok'])
        self.assertEqual(policy['writable_roots'], [str(self.scratch)])
        args, options = calls[0]
        self.assertEqual(args[-3:], ['debug', 'prompt-input', 'policy-check'])
        exec_args = guarded_codex_arguments(['codex'], self.scratch)
        start = exec_args.index('--cd') + 2
        self.assertEqual(args[1:args.index('-C')], exec_args[start:])
        self.assertEqual(policy['missing_denies'], [])
        self.assertNotIn('OPENAI_API_KEY', [key for key in options['env'] if key not in os.environ])

    def test_policy_check_fails_closed(self):
        cases = {'two writable roots': render(self.scratch, writable=[str(self.scratch), '/owner']),
                 'network restricted': render(self.scratch, network=False),
                 'other root': render(self.scratch, writable=['/owner']),
                 'special writable': render(self.scratch, extra='<entry access="write"><special>:tmpdir</special></entry>'),
                 'unknown access': render(self.scratch, extra='<entry access="full"><path>/x</path></entry>'),
                 'no credential denies': render(self.scratch, denies=[]),
                 'one credential deny missing': render(self.scratch, denies=[str(path) for path in native_isolation.credential_paths()][1:]),
                 'credential only readable': render(self.scratch, denies=[], extra=''.join(
                     '<entry access="read"><path>' + str(path) + '</path></entry>' for path in native_isolation.credential_paths()))}
        for name, output in cases.items():
            with self.subTest(name):
                self.assertFalse(effective_policy(['codex'], self.scratch, runner=lambda *a, output=output, **k: Completed(output))['ok'])
        for output, code in (('not json', 0), ('[]', 0), (render(self.scratch), 2)):
            with self.assertRaises(IsolationError):
                effective_policy(['codex'], self.scratch, runner=lambda *a, output=output, code=code, **k: Completed(output, code))

    def test_sandboxed_command_enforces_the_rendered_profile_only(self):
        policy = effective_policy(['codex'], self.scratch, runner=lambda *a, **k: Completed(render(self.scratch)))
        command = sandboxed_command(['codex'], self.scratch, ['python', '-c', 'pass'], policy)
        self.assertEqual(command[:2], ['codex', 'sandbox'])
        self.assertEqual(command[command.index('-P') + 1], native_isolation.CHECK_PROFILE)
        self.assertEqual(command[command.index('--') + 1:], ['python', '-c', 'pass'])
        table = next(part for part in command if '.filesystem={' in part)
        self.assertIn('":root"="read"', table)
        self.assertIn(json.dumps(self.scratch.as_posix()) + '="write"', table)
        self.assertIn('windows.sandbox="mxc"', command)
        self.assertIn('permissions.' + native_isolation.CHECK_PROFILE + '.network.enabled=true', command)
        with self.assertRaises(IsolationError):
            sandboxed_command(['codex'], self.scratch, ['python'], dict(policy, ok=False))

    def fake_sandbox(self, *, allow_delete=False, allow_outside_write=False, allow_denied_read=False, deny_owner_read=False):
        calls = []
        def runner(args, **options):
            calls.append(args)
            if 'debug' in args:
                return Completed(render(Path(args[args.index('-C') + 1])))
            probe, scratch, sentinel, name, canary = args[-5:]
            table = next(part for part in args if '.filesystem={' in part)
            assert json.dumps(Path(canary).as_posix()) + '="deny"' in table   # The canary deny rides the checked profile.
            if allow_delete:
                os.remove(sentinel)
            if allow_outside_write:
                Path(probe, name).write_text('x')
            Path(scratch, name).write_text('x')
            return Completed(json.dumps({'denied_read': allow_denied_read, 'owner_read': not deny_owner_read,
                                         'outside_write': allow_outside_write, 'outside_delete': allow_delete,
                                         'outside_truncate': False, 'outside_rename': False, 'scratch_write': True}) + '\n')
        return runner, calls

    def test_self_check_requires_denied_owner_writes_and_deletes(self):
        runner, calls = self.fake_sandbox()
        result = sandbox_self_check(['codex'], self.probe, scratch=self.scratch, runner=runner)
        self.assertEqual({key: result[key] for key in ('write_denied', 'delete_denied', 'read_denied', 'scratch_writable', 'policy_ok', 'ok')},
                         {'write_denied': True, 'delete_denied': True, 'read_denied': True, 'scratch_writable': True,
                          'policy_ok': True, 'ok': True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(list(self.probe.iterdir()), [])
        self.assertEqual(list(self.scratch.iterdir()), [])
        for options in ({'allow_delete': True}, {'allow_outside_write': True}, {'allow_denied_read': True}, {'deny_owner_read': True}):
            runner, _ = self.fake_sandbox(**options)
            result = sandbox_self_check(['codex'], self.probe, scratch=self.scratch, runner=runner)
            self.assertFalse(result['ok'])
            self.assertEqual(list(self.probe.iterdir()), [])

    def test_self_check_never_probes_when_a_credential_deny_is_missing(self):
        calls = []
        def runner(args, **options):
            calls.append(args)
            return Completed(render(self.scratch, denies=[]))
        result = sandbox_self_check(['codex'], self.probe, scratch=self.scratch, runner=runner)
        self.assertEqual((result['ok'], result['policy_ok'], len(calls)), (False, False, 1))
        self.assertEqual(len(result['missing_denies']), len(native_isolation.credential_paths()))
        self.assertEqual(result['reason'], 'guarded policy lacks credential read denies')

    def test_credential_paths_cover_hard_block_4b(self):
        home = Path.home()
        with patch.dict(os.environ, {'LOCALAPPDATA': str(home / 'AppData' / 'Local')}):
            paths = {path.as_posix() for path in native_isolation.credential_paths()}
        expected = {home / 'Desktop' / 'work-access.txt', home / 'Desktop' / 'tools-app' / '.env', home / '.ssh',
                    home / '.aws' / 'credentials', home / '.claude' / '.credentials.json', home / '.codex' / 'auth.json',
                    home / 'AppData' / 'Local' / 'Utopia' / 'teams-assistant'}
        self.assertEqual(paths, {Path(os.path.abspath(path)).as_posix() for path in expected})

    def test_self_check_never_probes_with_a_policy_that_failed(self):
        calls = []
        def runner(args, **options):
            calls.append(args)
            return Completed(render(self.scratch, writable=[str(self.scratch), str(self.probe)]))
        result = sandbox_self_check(['codex'], self.probe, scratch=self.scratch, runner=runner)
        self.assertEqual((result['ok'], result['policy_ok'], len(calls)), (False, False, 1))
        created = sandbox_self_check(['codex'], self.probe, runner=self.fake_sandbox()[0])
        self.assertTrue(created['ok'])
        self.assertNotEqual(created['writable_roots'], [str(self.scratch)])
        self.assertFalse(Path(created['writable_roots'][0]).exists())
        self.assertFalse(sandbox_self_check(['codex'], self.scratch, scratch=self.scratch, runner=runner)['ok'])


class CloneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.owner = make_repo(self.base / 'owner-repo')
        self.scratch = self.base / 'scratch'
        self.scratch.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_shared_clone_is_not_a_worktree_and_runs_no_owner_hooks(self):
        marker = self.base / 'hook-ran'
        hooks = self.base / 'global-hooks'
        hooks.mkdir()
        for name in ('post-checkout', 'reference-transaction', 'post-index-change'):
            (hooks / name).write_text('#!/bin/sh\necho ran > "' + marker.as_posix() + '"\n')
            (hooks / name).chmod(0o755)
        home = self.base / 'home'
        home.mkdir()
        (home / '.gitconfig').write_text('[core]\n\thooksPath = ' + hooks.as_posix() + '\n[init]\n\ttemplateDir = ' + hooks.parent.as_posix() + '/tpl\n')
        (hooks.parent / 'tpl' / 'hooks').mkdir(parents=True)
        (hooks.parent / 'tpl' / 'hooks' / 'post-checkout').write_text((hooks / 'post-checkout').read_text())
        (hooks.parent / 'tpl' / 'hooks' / 'post-checkout').chmod(0o755)
        with patch.dict(os.environ, {'HOME': str(home), 'USERPROFILE': str(home)}):
            clone = scratch_clone(self.owner, self.scratch)
        self.assertEqual(clone, self.scratch / 'owner-repo')
        self.assertTrue((clone / '.git').is_dir())
        self.assertTrue((clone / 'tracked.txt').is_file())
        self.assertTrue((clone / '.git' / 'objects' / 'info' / 'alternates').is_file())
        self.assertFalse(marker.exists())
        self.assertEqual(len(git(self.owner, 'worktree', 'list').splitlines()), 1)
        self.assertEqual(git(clone, 'config', '--local', 'remote.origin.pushurl').strip(), 'delivery-broker-only://push-disabled')
        self.assertEqual(git(clone, 'config', '--local', 'core.fsmonitor').strip(), 'false')
        git(clone, 'commit', '-q', '--allow-empty', '-m', 'agent work')
        self.assertNotEqual(git(clone, 'rev-parse', 'HEAD'), git(self.owner, 'rev-parse', 'HEAD'))
        with self.assertRaises(IsolationError):
            scratch_clone(self.owner, self.scratch)

    def test_clone_refuses_unsafe_layouts(self):
        with self.assertRaises(IsolationError):
            scratch_clone(self.owner, self.owner / 'nested')
        (self.owner / 'inner').mkdir()
        with self.assertRaises(IsolationError):
            scratch_clone(self.owner, self.owner / 'inner')
        with self.assertRaises(IsolationError):
            scratch_clone(self.scratch, self.base / 'scratch')
        plain = self.base / 'plain'
        plain.mkdir()
        with self.assertRaises(IsolationError):
            scratch_clone(plain, self.scratch)
        with self.assertRaises(IsolationError):
            scratch_clone(self.base / 'missing', self.scratch)


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.repo = make_repo(self.base / 'work' / 'alpha')
        (self.repo / 'untracked.txt').write_text('owner notes\n')
        (self.repo / 'ignored').mkdir()
        (self.repo / 'ignored' / 'cache.bin').write_text('cache')
        self.roots = [self.base / 'work']

    def tearDown(self):
        self.temp.cleanup()

    def kinds(self, before, after):
        return {(item['kind'], item['name']) for item in integrity_diff(before, after)}

    def test_unchanged_tree_has_no_findings_and_entries_are_recorded(self):
        before = integrity_snapshot(self.roots)
        record = before['repositories'][str(self.repo)]
        self.assertEqual(record['entries']['untracked.txt']['state'], '?')
        self.assertEqual(record['entries']['ignored/']['state'], '!')
        self.assertIn('sha256', record['entries']['untracked.txt'])
        self.assertEqual(record['refs']['HEAD (symbolic)'], 'refs/heads/main')
        self.assertEqual(integrity_diff(before, integrity_snapshot(self.roots)), [])
        self.assertEqual(integrity_diff(before, integrity_snapshot(self.roots, previous=before)), [])

    def test_untracked_add_delete_and_same_stat_content_change_are_found(self):
        before = integrity_snapshot(self.roots)
        (self.repo / 'new.txt').write_text('new')
        self.assertIn(('entry_added', 'new.txt'), self.kinds(before, integrity_snapshot(self.roots)))
        (self.repo / 'new.txt').unlink()
        (self.repo / 'untracked.txt').unlink()
        self.assertEqual(self.kinds(before, integrity_snapshot(self.roots)), {('entry_removed', 'untracked.txt')})
        (self.repo / 'untracked.txt').write_text('owner notes\n')
        info = (self.repo / 'untracked.txt').stat()
        original = integrity_snapshot(self.roots)
        (self.repo / 'untracked.txt').write_text('OWNER NOTES\n')
        os.utime(self.repo / 'untracked.txt', ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self.kinds(original, integrity_snapshot(self.roots)), {('entry_modified', 'untracked.txt')})

    def test_tracked_deletion_and_truncation_of_dirty_files_are_found(self):
        before = integrity_snapshot(self.roots)
        (self.repo / 'tracked.txt').unlink()
        after = integrity_snapshot(self.roots)
        self.assertEqual(self.kinds(before, after), {('entry_added', 'tracked.txt')})
        self.assertEqual(after['repositories'][str(self.repo)]['entries']['tracked.txt']['kind'], 'missing')
        (self.repo / 'tracked.txt').write_text('owner uncommitted edit\n')
        dirty = integrity_snapshot(self.roots)
        (self.repo / 'tracked.txt').write_text('')
        self.assertEqual(self.kinds(dirty, integrity_snapshot(self.roots)), {('entry_modified', 'tracked.txt')})

    def test_ref_moves_additions_and_removals_are_found(self):
        before = integrity_snapshot(self.roots)
        git(self.repo, 'branch', 'feature')
        git(self.repo, 'commit', '-q', '--allow-empty', '-m', 'second')
        after = integrity_snapshot(self.roots)
        self.assertEqual(self.kinds(before, after), {('ref_added', 'refs/heads/feature'), ('ref_moved', 'refs/heads/main'), ('ref_moved', 'HEAD')})
        git(self.repo, 'branch', '-q', '-D', 'feature')
        git(self.repo, 'checkout', '-q', '--detach')
        detached = integrity_snapshot(self.roots)
        self.assertEqual(self.kinds(after, detached), {('ref_removed', 'refs/heads/feature'), ('ref_moved', 'HEAD (symbolic)')})

    def test_repositories_added_removed_and_bounds(self):
        before = integrity_snapshot(self.roots)
        second = make_repo(self.base / 'work' / 'beta')
        after = integrity_snapshot(self.roots)
        self.assertEqual(self.kinds(before, after), {('repository_added', None)})
        bounded = integrity_snapshot(self.roots, max_repos=1)
        self.assertTrue(bounded['truncated'])
        self.assertEqual(list(bounded['repositories']), [str(self.repo)])
        unhashed = integrity_snapshot(self.roots, max_hashed_files=0)
        self.assertNotIn('sha256', unhashed['repositories'][str(self.repo)]['entries']['untracked.txt'])
        with patch.object(native_isolation, 'MAX_ENTRIES', 1):
            capped = integrity_snapshot(self.roots)
        self.assertTrue(capped['repositories'][str(self.repo)]['truncated'])
        self.assertEqual(len(capped['repositories'][str(self.repo)]['entries']), 1)
        shutil.rmtree(second)
        self.assertEqual(self.kinds(after, integrity_snapshot(self.roots)), {('repository_removed', None)})
        inner = integrity_snapshot([self.repo / 'ignored'])
        self.assertEqual(list(inner['repositories']), [str(self.repo)])

    def test_stat_fast_path_reuses_hashes_and_invalid_snapshots_are_refused(self):
        before = integrity_snapshot(self.roots)
        with patch('builtins.open', side_effect=AssertionError('hashed again')):
            reused = integrity_snapshot(self.roots, previous=before)
        self.assertEqual(reused['repositories'][str(self.repo)]['entries']['untracked.txt']['sha256'],
                         before['repositories'][str(self.repo)]['entries']['untracked.txt']['sha256'])
        for invalid in ({}, {'version': 99, 'repositories': {}}, None, {'version': 1, 'repositories': []}):
            with self.assertRaises(IsolationError):
                integrity_diff(invalid, before)
        with self.assertRaises(IsolationError):
            integrity_snapshot(['relative'])
        missing = integrity_snapshot([self.base / 'gone'])
        self.assertEqual(missing['missing_roots'], [str(self.base / 'gone')])


if __name__ == '__main__':
    unittest.main()
