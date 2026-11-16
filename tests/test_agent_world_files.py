"""Local folder access: real offline subprocesses and bounded server-owned roots."""
import hashlib
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

import test_agent_world_live as live_tests

live = live_tests.live
ROOT = Path(__file__).resolve().parents[1]


class LocalFilesTests(unittest.TestCase):
    setUp = live_tests.LiveTests.setUp
    tearDown = live_tests.LiveTests.tearDown
    request = live_tests.LiveTests.request
    wait = live_tests.LiveTests.wait

    def test_contract_names_drive_types_and_bounds(self):
        raw = (ROOT / 'apps/agent-world/local-files.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '32394612a54deabec9d02082ebe631cbd2cef5d2d48965f10e3bddf23f232eaa')
        contract = json.loads(raw)
        for row in contract['names']:
            self.assertEqual(live.local_files.name_matches(row['name'], row['message']), row['matches'])
        self.assertEqual(contract['limits']['roots'], live.local_files.MAX_ROOTS)
        self.assertEqual(contract['limits']['scanEntries'], live.local_files.MAX_SCAN)
        self.assertEqual(contract['limits']['hints'], live.local_files.MAX_HINTS)
        self.assertEqual(live.local_files.windows_roots(0b11100, lambda path: {'C': 3, 'D': 4, 'E': 2}[path[0]]), ['C:\\', 'E:\\'])

    def test_root_validation_and_browser_injection(self):
        self.assertEqual(live.local_files.normalize_roots([self.root, self.root]), (self.root,))
        for roots in (['relative'], ['//server/share'], [r'\\server\share'], [r'\\?\C:\device'], [str(self.root) + '\x00'], [self.root] * 33):
            with self.subTest(roots=repr(roots)), self.assertRaises((ValueError, OSError)):
                live.local_files.normalize_roots(roots)
        with self.assertRaises(live.LiveError):
            live.validate_request(self.request(readRoots=[str(self.root)]), True)

    def test_named_project_hints_find_nested_desktop_folder_without_reading_contents(self):
        target = self.root / 'Desktop/docker-dev/acmecorp'
        target.mkdir(parents=True)
        (target / 'README.md').write_text('PRIVATE_FILE_MARKER', encoding='utf-8')
        (self.root / 'Desktop/deeper/inside/acmecorp').mkdir(parents=True)
        with patch.object(Path, 'read_text', side_effect=AssertionError('Discovery must not read file contents')):
            self.assertEqual(live.local_files.project_hints('Can you access my AcmeCorp project?', [self.root], home=self.root), [str(target)])
            self.assertEqual(live.local_files.project_hints('What is happening?', [self.root], home=self.root), [])
            self.assertEqual(live.local_files.project_hints('AcmeCorp', [self.workspace], home=self.root), [])

    def test_read_only_adapter_receives_roots_but_write_never_does(self):
        for provider in ('codex', 'claude'):
            command = live.providers.launch_command(provider, ['fixture'], 'read-only', self.workspace, read_roots=[self.root])
            if provider == 'claude':
                self.assertEqual(command[command.index('--add-dir') + 1], str(self.root))
                self.assertEqual(command[command.index('--tools') + 1], 'Read,Glob,Grep')
                self.assertIn('--restricted', command)
            else:
                self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
                self.assertNotIn('--add-dir', command)  # Codex's flag grants write roots, not read roots.
            with self.assertRaises(ValueError):
                live.providers.launch_command(provider, ['fixture'], 'workspace-write', self.workspace, read_roots=[self.root])

    def test_real_offline_transport_reads_target_outside_app_workspace(self):
        target = self.root / 'Desktop/docker-dev/acmecorp'
        target.mkdir(parents=True)
        (target / 'README.md').write_text('LOCAL_PROJECT_MARKER', encoding='utf-8')
        with patch.object(Path, 'home', return_value=self.root):
            manager = live.LiveQueue(self.workspace, self.root / 'private', read_roots=[self.root],
                                     provider_commands={'claude': [sys.executable, str(ROOT / 'tests/fixtures/fake_claude.py')]}, discover_providers=False)
            self.managers.append(manager)
            job = manager.submit(self.request(title='Can you access my acmecorp project on my desktop?',
                                               brief='Can you access my acmecorp project on my desktop?', provider='claude', role='planner'))
            self.assertEqual(self.wait(manager, job['id'])['status'], 'completed')
        self.assertEqual(manager.view()['localReadRoots'], [str(self.root)])
        self.assertFalse(target.is_relative_to(self.workspace))
        self.assertNotIn('LOCAL_PROJECT_MARKER', manager.history.read_text())

    def test_permission_denials_have_a_specific_status_without_private_details(self):
        manager = live.LiveQueue(self.workspace, self.root / 'private',
                                 provider_commands={'claude': [sys.executable, str(ROOT / 'tests/fixtures/fake_claude.py')]}, discover_providers=False)
        self.managers.append(manager)
        job = manager.submit(self.request(title='PERMISSION_DENIED', provider='claude'))
        outcome = self.wait(manager, job['id'])
        self.assertEqual(outcome['status'], 'failed')
        self.assertTrue(outcome['activity'].startswith('File access was denied.'))
        self.assertNotIn('PRIVATE_DENIED_PATH', manager.history.read_text())


if __name__ == '__main__':
    unittest.main()
