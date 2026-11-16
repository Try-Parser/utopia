"""Offline native receipt contract and parent watcher lifecycle; no Windows UI."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import work_browser_consent as consent
from teams_assistant.work_browser_policy import WorkBrowserError


def baseline(now=100):
    return {'version': 1, 'status': 'baseline_clear', 'complete': True, 'signed_exact_chrome': True,
        'profile_exact': True, 'node_candidates': 0, 'prompt_count': 0, 'allow_count': 0, 'cancel_count': 0,
        'checked_epoch': now, 'parent_created': 900, 'chrome_pid': 10, 'chrome_created': 1000,
        'chrome_sha256': 'a' * 64, 'profile_sha256': 'b' * 64, 'windows': [20], 'window_keys': {'20': 'c' * 64}}


def observation(state, **changes):
    return {'version': 1, 'status': 'invoked', 'request_token': state['request_token'],
        'prompt_observed': True, 'complete': True, 'chrome_pid': state['baseline']['chrome_pid'],
        'chrome_created': state['baseline']['chrome_created'], 'connector_pid': state['connector_pid'],
        'connector_created': state['connector_created'], 'window': 20, 'scope_sha256': 'd' * 64,
        'allow_sha256': 'e' * 64, 'cancel_sha256': 'f' * 64, 'observed_epoch': state['started_epoch'],
        'allow_attempted': True, 'cancel_attempted': False, 'invoke_completed': True,
        'allow_invoked': True, 'cancel_invoked': False, **changes}


def diagnostic(**changes):
    return {'version': 1, 'status': 'denied', 'mode': 'watch', 'stage': 'ownership_inventory',
            'reason': 'metadata_deadline', 'exception_category': 'none', **changes}


class Process:
    pid = 1234
    status = None

    def poll(self):
        return self.status


class Backend:
    def __init__(self):
        self.calls = []
        self.base = baseline()
        self.observe = True
        self.complete = True
        self.ready = threading.Event()
        self.cancel_result = True
        self.diagnostic = None

    def identity(self, process):
        return 2000

    def run(self, mode, path, receipt, **options):
        self.calls.append(mode)
        state = consent._load(path)
        if self.diagnostic is not None:
            consent._write(Path(str(receipt) + '.diagnostic'), self.diagnostic)
        if mode == 'baseline':
            consent._write(receipt, self.base)
        elif mode == 'watch':
            if self.observe:
                consent._write(receipt, observation(state, status='invoked' if self.complete else 'observed',
                    invoke_completed=self.complete, allow_invoked=self.complete))
            self.ready.set()
            options['stop'].wait(2)
        else:
            consent._write(receipt, observation(state, allow_attempted=False, allow_invoked=False,
                cancel_attempted=True, cancel_invoked=self.cancel_result,
                observed_epoch=state['observed']['observed_epoch']))


class ReceiptTests(unittest.TestCase):
    def test_safe_diagnostic_enums_refuse_raw_messages_extra_fields_and_unknown_categories(self):
        self.assertEqual(consent.validate_diagnostic(diagnostic()), diagnostic())
        for changes in ({'version': True}, {'stage': 'private details'}, {'reason': 'PRIVATE_CANARY'},
                        {'exception_category': 'PRIVATE_CANARY'}, {'mode': 'click'}, {'status': 'ok'},
                        {'message': 'PRIVATE_CANARY'}, {'argv': ['PRIVATE_CANARY']}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                consent.validate_diagnostic(diagnostic(**changes))

    def test_complete_exact_no_prompt_baseline_is_accepted(self):
        self.assertIsNotNone(consent.validate_baseline(baseline(), now=100.1))

    def test_old_future_incomplete_unsigned_or_prompt_baseline_refuses(self):
        vectors = [('checked_epoch', 69), ('checked_epoch', 101), ('complete', False),
            ('signed_exact_chrome', False), ('profile_exact', False), ('node_candidates', 1),
            ('prompt_count', 1), ('allow_count', 1), ('cancel_count', 1), ('windows', []),
            ('windows', [20, 20]), ('window_keys', {'20': 'not-a-hash'}), ('node_candidates', False),
            ('parent_created', 0), ('version', True)]
        for field, value in vectors:
            with self.subTest(field=field, value=value), self.assertRaises(WorkBrowserError):
                consent.validate_baseline({**baseline(), field: value}, now=100)

    def test_raw_page_text_or_unknown_receipt_properties_are_refused(self):
        with self.assertRaises(WorkBrowserError):
            consent.validate_baseline({**baseline(), 'owner_document': 'must not enter this contract'}, now=100)

    def state(self):
        return {'request_token': 'a' * 64, 'baseline': baseline(), 'connector_pid': 1234,
                'connector_created': 2000, 'started_epoch': 101, 'deadline_epoch': 141}

    def test_exact_current_observation_is_accepted(self):
        state = self.state()
        consent.validate_observation(observation(state), state)

    def test_predating_expired_other_chrome_node_window_or_request_observation_refuses(self):
        state = self.state()
        vectors = [('observed_epoch', 100.9), ('observed_epoch', 141), ('chrome_created', 1001),
            ('chrome_pid', 11), ('connector_created', 2001), ('connector_pid', 1235), ('window', 21),
            ('request_token', 'b' * 64), ('complete', False), ('scope_sha256', 'bad'),
            ('allow_invoked', 'yes'), ('invoke_completed', False)]
        for field, value in vectors:
            with self.subTest(field=field), self.assertRaises(WorkBrowserError):
                consent.validate_observation(observation(state, **{field: value}), state)

    def test_unknown_observation_fields_and_non_boolean_action_proofs_refuse(self):
        state = self.state()
        with self.assertRaises(WorkBrowserError):
            consent.validate_observation({**observation(state), 'raw_label': 'private'}, state)
        with self.assertRaises(WorkBrowserError):
            consent.validate_observation(observation(state, cancel_attempted=1), state)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = patch.dict(os.environ, {'LOCALAPPDATA': str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        self.backend = Backend()
        self.epoch = 100.1
        self.process = Process()
        self.command = [str(self.root / 'node.exe'), str(consent.NATIVE_RESOURCE.with_name('work_browser_driver.mjs')),
                        '--profile', str(self.root / 'Google/Chrome/User Data')]
        self.watcher = self.create()
        self.addCleanup(self.watcher.close)

    def create(self, **options):
        return consent.NativeConsentWatcher(profile=self.root / 'Google/Chrome/User Data',
            command=options.pop('command', self.command), node_sha256='a' * 64, script_sha256='b' * 64,
            _backend=self.backend, _clock=lambda: self.epoch, **options)

    def arm(self):
        self.watcher.capture_baseline()
        self.watcher.arm(process=self.process, parent_pid=os.getpid())
        self.assertTrue(self.backend.ready.wait(1))

    def test_baseline_precedes_arm_and_success_stops_watcher_without_cancel(self):
        self.arm()
        self.watcher.stop(attached=True)
        self.process.status = 0
        self.assertFalse(self.watcher.cancel_failed_owned_prompt())
        evidence = self.watcher.evidence()
        self.assertEqual(self.backend.calls, ['baseline', 'watch'])
        self.assertTrue(evidence['native_debug_attachment_confirmed'])
        self.assertTrue(evidence['native_debug_allow_invoked'])
        self.assertTrue(evidence['native_debug_watcher_stopped'])
        self.assertFalse(self.watcher.thread.is_alive())

    def test_cannot_arm_without_baseline_or_rearm_initial_attachment(self):
        with self.assertRaises(WorkBrowserError):
            self.watcher.arm(process=self.process, parent_pid=os.getpid())
        self.arm()
        with self.assertRaises(WorkBrowserError):
            self.watcher.arm(process=self.process, parent_pid=os.getpid())
        self.watcher.stop(attached=False)
        with self.assertRaises(WorkBrowserError):
            self.watcher.capture_baseline()

    def test_expired_baseline_dead_connector_or_wrong_parent_refuses(self):
        self.watcher.capture_baseline()
        for condition in ('expired', 'dead', 'parent'):
            self.epoch = 131 if condition == 'expired' else 100.1
            self.process.status = 0 if condition == 'dead' else None
            with self.subTest(condition=condition), self.assertRaises(WorkBrowserError):
                self.watcher.arm(process=self.process, parent_pid=-1 if condition == 'parent' else os.getpid())
        self.assertEqual(self.backend.calls, ['baseline'])

    def test_cancel_requires_failed_stopped_watcher_exited_owned_node_and_observed_prompt(self):
        self.arm()
        self.watcher.stop(attached=False)
        self.assertFalse(self.watcher.cancel_failed_owned_prompt())
        self.assertNotIn('cancel', self.backend.calls)

    def test_only_own_observed_failed_prompt_is_cancelled_once_after_node_exit(self):
        self.arm()
        self.watcher.stop(attached=False)
        self.process.status = 0
        self.assertTrue(self.watcher.cancel_failed_owned_prompt())
        self.assertFalse(self.watcher.cancel_failed_owned_prompt())
        self.assertEqual(self.backend.calls.count('cancel'), 1)
        self.assertTrue(self.watcher.evidence()['native_debug_cancel_invoked'])

    def test_failed_attachment_without_new_observation_never_cancels_stale_ui(self):
        self.backend.observe = False
        self.arm()
        self.watcher.stop(attached=False)
        self.process.status = 0
        self.assertFalse(self.watcher.cancel_failed_owned_prompt())
        self.assertNotIn('cancel', self.backend.calls)

    def test_changed_prompt_process_proof_refuses_cleanup(self):
        self.arm()
        self.watcher.stop(attached=False)
        self.process.status = 0
        value = consent._load(self.watcher.receipt)
        value['connector_created'] += 1
        consent._write(self.watcher.receipt, value)
        self.assertFalse(self.watcher.cancel_failed_owned_prompt())
        self.assertNotIn('cancel', self.backend.calls)

    def test_lost_invoke_receipt_preserves_unknown_outcome(self):
        self.backend.complete = False
        self.arm()
        self.watcher.stop(attached=False)
        evidence = self.watcher.evidence()
        self.assertTrue(evidence['native_debug_allow_attempted'])
        self.assertTrue(evidence['native_debug_outcome_unknown'])
        self.assertFalse(evidence['native_debug_allow_invoked'])

    def test_metadata_diagnostic_preserves_attempted_unknown_effect_and_no_raw_fields(self):
        self.backend.complete = False
        self.arm()
        consent._write(self.watcher.diagnostic, diagnostic(status='failed', reason='native_failure',
            stage='pre_invoke_ownership', exception_category='runtime'))
        self.watcher.stop(attached=False)
        evidence = self.watcher.evidence()
        self.assertTrue(evidence['native_debug_allow_attempted'])
        self.assertTrue(evidence['native_debug_outcome_unknown'])
        self.assertTrue(evidence['native_debug_reason_native_failure'])
        self.assertTrue(evidence['native_debug_exception_runtime'])
        self.assertTrue(evidence['native_debug_helper_failed'])
        self.assertNotIn('runtime', evidence.values())

    def test_metadata_deadline_blocks_without_any_approval_or_observation(self):
        self.watcher.capture_baseline()
        self.backend.observe = False
        self.backend.diagnostic = diagnostic()
        self.watcher.arm(process=self.process, parent_pid=os.getpid())
        self.assertTrue(self.backend.ready.wait(1))
        self.watcher.stop(attached=False)
        flags = self.watcher.evidence()
        self.assertTrue(flags['native_debug_reason_metadata_deadline'])
        self.assertTrue(flags['native_debug_helper_failed'])
        self.assertFalse(flags['native_debug_allow_attempted'])
        self.assertFalse(flags['native_debug_prompt_observed'])
        self.process.status = 0
        self.assertFalse(self.watcher.cancel_failed_owned_prompt())
        self.assertNotIn('cancel', self.backend.calls)

    def test_metadata_recovers_without_helper_failure_or_new_attachment_deadline(self):
        self.watcher.capture_baseline()
        self.backend.diagnostic = diagnostic(status='recovered', reason='metadata_incomplete')
        self.watcher.arm(process=self.process, parent_pid=os.getpid(), timeout=12)
        self.assertTrue(self.backend.ready.wait(1))
        deadline = self.watcher.state['deadline_epoch']
        self.watcher.stop(attached=True)
        self.assertEqual(self.watcher.state['deadline_epoch'], deadline)
        self.assertEqual(deadline, self.epoch + 12)
        self.assertTrue(self.watcher.evidence()['native_debug_reason_metadata_incomplete'])
        self.assertFalse(self.watcher.evidence()['native_debug_helper_failed'])

    def test_incomplete_baseline_diagnostic_is_retained_when_backend_exits_before_receipt(self):
        def refuse(mode, path, receipt, **options):
            consent._write(Path(str(receipt) + '.diagnostic'), diagnostic(mode='baseline',
                stage='baseline_inventory', reason='metadata_denied'))
            raise OSError('PRIVATE_CANARY')
        self.backend.run = refuse
        with self.assertRaises(WorkBrowserError) as failure:
            self.watcher.capture_baseline()
        self.assertNotIn('PRIVATE_CANARY', str(failure.exception))
        self.assertTrue(self.watcher.evidence()['native_debug_reason_metadata_denied'])
        self.assertTrue(self.watcher.evidence()['native_debug_helper_failed'])

    def test_malformed_diagnostic_cannot_export_untrusted_error_or_change_invocation_receipt(self):
        self.arm()
        before = self.watcher.receipt.read_bytes()
        consent._write(self.watcher.diagnostic, diagnostic(reason='PRIVATE_CANARY'))
        self.watcher.stop(attached=True)
        self.assertEqual(before, self.watcher.receipt.read_bytes())
        self.assertTrue(self.watcher.evidence()['native_debug_helper_failed'])
        self.assertNotIn('PRIVATE_CANARY', json.dumps(self.watcher.evidence()))

    def test_close_releases_helper_and_transient_files_without_killing_connector(self):
        self.arm()
        directory = self.watcher.root
        self.watcher.close()
        self.assertFalse(directory.exists())
        self.assertIsNone(self.process.poll())
        self.assertFalse(self.watcher.thread.is_alive())

    def test_audit_evidence_is_flat_machine_flags_and_resource_hash_only(self):
        self.arm()
        self.watcher.stop(attached=True)
        evidence = self.watcher.evidence()
        self.assertTrue(all(name.islower() and name.replace('_', '').isalnum() for name in evidence))
        self.assertTrue(all(type(value) is bool or name.endswith('_sha256') and consent._hex(value)
                            for name, value in evidence.items()))
        wire = json.dumps(evidence)
        self.assertNotIn(str(self.root), wire)
        self.assertNotIn(self.watcher.state['request_token'], wire)

    def test_unapproved_profile_generic_script_and_wrong_profile_switch_refuse(self):
        for position, value in ((1, str(self.root / 'generic-clicker.mjs')), (2, '--autoConnect'),
                                (3, str(self.root / 'other-profile'))):
            command = list(self.command)
            command[position] = value
            with self.subTest(position=position), self.assertRaises(WorkBrowserError):
                self.create(command=command)


class ResourceTests(unittest.TestCase):
    def test_native_resource_is_checksum_pinned_and_has_no_legacy_ui_pattern(self):
        raw = consent.NATIVE_RESOURCE.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), consent.NATIVE_SHA256)
        source = raw.decode()
        self.assertNotIn('LegacyIAccessible', source)
        self.assertNotIn('10018', source)
        self.assertNotIn('SetFocus', source)

    def test_inventory_contract_covers_unknown_recovery_foreign_and_ambiguous_processes(self):
        raw = (ROOT / 'apps/teams-assistant/work-browser.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '9eed225020a5bbc4de43a0601cf6c72f6d1383eb3952f9bfcc95ca58911c74ba')
        vectors = json.loads(raw)['native_inventory_vectors']
        self.assertEqual(len(vectors), 10)
        unknown = [vector for vector in vectors if not vector['complete']]
        self.assertTrue(all(vector['exact_candidate'] is False for vector in unknown))
        self.assertEqual(next(v for v in vectors if v['id'] == 'complete_exact_candidate')['candidate_pids'], [12])
        self.assertFalse(next(v for v in vectors if v['id'] == 'ambiguous_candidates')['exact_candidate'])


class SystemExecutableTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.system = self.root / 'os/System32'
        self.executable = self.system / 'WindowsPowerShell/v1.0/powershell.exe'
        self.executable.parent.mkdir(parents=True)
        self.executable.write_bytes(b'synthetic OS executable')

    def api(self, directory=None, result=None):
        directory = str(directory or self.system)
        class GetSystemDirectory:
            def __call__(self, buffer, maximum):
                buffer.value = directory
                return len(directory) if result is None else result
        return SimpleNamespace(GetSystemDirectoryW=GetSystemDirectory())

    def test_os_directory_api_ignores_untrusted_systemroot_windir_and_path(self):
        fake = self.root / 'untrusted'
        with patch.dict(os.environ, {'SystemRoot': str(fake), 'WINDIR': str(fake), 'PATH': str(fake)}), \
             patch.object(consent.ctypes, 'WinDLL', return_value=self.api(), create=True) as loader:
            self.assertEqual(consent._system_powershell(), self.executable)
            loader.assert_called_once_with('kernel32', use_last_error=True)

    def test_fixed_os_executable_allows_its_hardlink_but_private_validator_stays_strict(self):
        os.link(self.executable, self.root / 'WinSxS-hardlink.exe')
        self.assertGreater(self.executable.stat().st_nlink, 1)
        with patch.object(consent, '_system_directory', return_value=self.system):
            self.assertEqual(consent._system_powershell(), self.executable)
        with self.assertRaises(ValueError):
            consent._file(self.executable, 16 * 1024 * 1024)
        private = self.root / 'private-state.json'
        private.write_text('{}'); os.link(private, self.root / 'private-copy.json')
        with self.assertRaises(ValueError):
            consent._load(private)

    def test_fixed_system_path_rejects_linked_missing_and_nonregular_executables(self):
        self.executable.unlink()
        with patch.object(consent, '_system_directory', return_value=self.system):
            with self.assertRaises(OSError): consent._system_powershell()
            self.executable.mkdir()
            with self.assertRaises(OSError): consent._system_powershell()
            self.executable.rmdir()
            outside = self.root / 'unapproved.exe'; outside.write_bytes(b'not system')
            self.executable.symlink_to(outside)
            with self.assertRaises(OSError): consent._system_powershell()

    def test_invalid_os_api_results_do_not_select_an_alternate_executable(self):
        for directory, result in ((self.system, 0), (self.system, 32768), ('relative', None)):
            with self.subTest(directory=directory, result=result), \
                 patch.object(consent.ctypes, 'WinDLL', return_value=self.api(directory, result), create=True):
                with self.assertRaises(OSError): consent._system_directory()


if __name__ == '__main__':
    unittest.main()
