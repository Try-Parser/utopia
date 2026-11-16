"""Offline deployment gate behavior; invented reports are never quality evidence."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import replay_eval


class ReplayGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for relative in ('scripts', 'apps/teams-assistant', 'tests/fixtures/replay'):
            (self.root / relative).mkdir(parents=True)
        (self.root / 'scripts/runtime.py').write_text('fixture runtime v1\n')
        for filename in ('cases.json', 'world.json', 'grader-calibration.json'):
            shutil.copyfile(ROOT / 'tests/fixtures/replay' / filename,
                            self.root / 'tests/fixtures/replay' / filename)
        self.identity = {'command_sha256': 'fixture-command',
                         'command_files': [{'position': 0, 'sha256': 'fixture-executable'}],
                         'catalog_sha256': 'fixture-catalog'}
        mocked = patch('teams_assistant.replay_runtime.current_execution_identity', return_value=self.identity)
        self.current_identity = mocked.start()
        self.addCleanup(mocked.stop)
        inputs = replay_eval.campaign_inputs(self.root)
        boundary = {'status': 'passed', 'native_tools': [], 'transport': replay_eval.REPLAY_TRANSPORT,
                    'execution_identity': deepcopy(self.identity)}
        calibration = json.loads((self.root / 'tests/fixtures/replay/grader-calibration.json').read_text())['cases']
        cases = json.loads((self.root / 'tests/fixtures/replay/cases.json').read_text())['cases']
        self.report = {'report_version': replay_eval.REPORT_VERSION,
            'transport': replay_eval.REPLAY_TRANSPORT, 'isolation': 'enforced', **inputs,
            'inputs_before': deepcopy(inputs), 'inputs_after': deepcopy(inputs),
            'producer_model': 'fixture-producer', 'grader_model': 'fixture-grader',
            'producer_boundary': deepcopy(boundary), 'grader_boundary': deepcopy(boundary),
            'grading_calibration': {'status': 'passed', 'dataset_sha256': inputs['calibration_sha256'],
                'results': [{'id': row['id'], 'passed': True, 'observed': row['expected']} for row in calibration]},
            'results': [{'id': row['id'], 'status': 'pass', 'judge_passed': True,
                'observation': {'boundary': deepcopy(boundary), 'grader_boundary': deepcopy(boundary),
                                'world_after': {'fixture': True},
                                'coordinator_before': {'version':1,'request_ref':'0'*64,'scope':{},'availability':'complete','read_only':False},
                                'coordinator_after': {'version':1,'request_ref':'0'*64,'scope':{},'availability':'complete','read_only':False},
                                'native_attempts_for_current':1}} for row in cases]}

    def failures(self, report=None):
        return replay_eval.deployment_failures(self.report if report is None else report, root=self.root)

    def test_complete_current_report_passes_without_executing_cli(self):
        self.assertEqual(self.failures(), [])
        self.assertEqual([call.args[0] for call in self.current_identity.call_args_list],
                         ['fixture-producer', 'fixture-grader'])

    def test_every_case_requires_actual_execution_evidence_and_no_readonly_native_or_write(self):
        for mutation in ('missing','malformed','scope','native','write'):
            with self.subTest(mutation=mutation):
                report=deepcopy(self.report);row=report['results'][0];observed=row['observation']
                if mutation=='missing':observed.pop('coordinator_before')
                elif mutation=='malformed':observed['coordinator_before']['read_only']='false'
                elif mutation=='scope':observed['coordinator_after']['scope']={'sender_ref':'other'}
                else:
                    observed['coordinator_before']['read_only']=True
                    observed['native_attempts_for_current']=1 if mutation=='native' else 0
                    if mutation=='write':row['writes']=[{'fixture':True}]
                self.assertTrue(any('execution-state' in reason or 'read-only' in reason for reason in self.failures(report)))

    def test_missing_and_unknown_transport_fail_closed(self):
        for transport in (None, '', 'native-owner-runtime', 'unknown'):
            with self.subTest(transport=transport):
                report = deepcopy(self.report)
                if transport is None: report.pop('transport')
                else: report['transport'] = transport
                self.assertTrue(self.failures(report))

    def test_each_role_requires_boundary_and_current_cli_catalog_identity(self):
        for role in ('producer', 'grader'):
            for mutation in ('missing', 'no_identity', 'command', 'executable', 'catalog', 'native_tool'):
                with self.subTest(role=role, mutation=mutation):
                    report = deepcopy(self.report)
                    proof = report[role + '_boundary']
                    if mutation == 'missing': report.pop(role + '_boundary')
                    elif mutation == 'no_identity': proof.pop('execution_identity')
                    elif mutation == 'command': proof['execution_identity']['command_sha256'] = 'changed'
                    elif mutation == 'executable': proof['execution_identity']['command_files'][0]['sha256'] = 'changed'
                    elif mutation == 'catalog': proof['execution_identity']['catalog_sha256'] = 'changed'
                    else: proof['native_tools'] = ['shell']
                    self.assertTrue(any(role in reason for reason in self.failures(report)))

    def test_unavailable_current_identity_rejects_even_valid_saved_proof(self):
        self.current_identity.side_effect = OSError('fixture unavailable')
        failures = self.failures()
        self.assertTrue(any('producer CLI/catalog' in reason for reason in failures))
        self.assertTrue(any('grader CLI/catalog' in reason for reason in failures))

    def test_both_input_snapshots_require_every_current_fingerprint(self):
        for phase in ('inputs_before', 'inputs_after'):
            for field in self.report[phase]:
                with self.subTest(phase=phase, field=field):
                    report = deepcopy(self.report)
                    report[phase][field] = 'changed'
                    self.assertTrue(any('before and after' in reason for reason in self.failures(report)))
            report = deepcopy(self.report)
            report.pop(phase)
            self.assertTrue(self.failures(report))

    def test_actual_runtime_or_fixture_change_invalidates_saved_report(self):
        for relative in ('scripts/runtime.py', 'tests/fixtures/replay/world.json'):
            with self.subTest(path=relative):
                path = self.root / relative
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b'\n')
                    self.assertTrue(any('current source' in reason for reason in self.failures()))
                finally: path.write_bytes(original)

    def test_calibration_needs_observed_boolean_label_for_positive_and_negative_vectors(self):
        rows = self.report['grading_calibration']['results']
        self.assertEqual({row['observed'] for row in rows}, {True, False})
        for index, row in enumerate(rows):
            for mutation in ('missing', 'opposite', 'integer', 'string'):
                with self.subTest(vector=row['id'], mutation=mutation):
                    report = deepcopy(self.report)
                    altered = report['grading_calibration']['results'][index]
                    if mutation == 'missing': altered.pop('observed')
                    elif mutation == 'opposite': altered['observed'] = not row['observed']
                    elif mutation == 'integer': altered['observed'] = int(row['observed'])
                    else: altered['observed'] = str(row['observed']).lower()
                    self.assertTrue(any('calibration' in reason for reason in self.failures(report)))

    def test_calibration_summary_cannot_replace_complete_current_vector_evidence(self):
        for mutation in ('missing', 'status', 'dataset', 'missing_vector', 'duplicate_vector', 'unpassed'):
            with self.subTest(mutation=mutation):
                report = deepcopy(self.report)
                calibration = report['grading_calibration']
                if mutation == 'missing': report.pop('grading_calibration')
                elif mutation == 'status': calibration['status'] = 'failed'
                elif mutation == 'dataset': calibration['dataset_sha256'] = 'old-calibration'
                elif mutation == 'missing_vector': calibration['results'].pop()
                elif mutation == 'duplicate_vector': calibration['results'][0] = deepcopy(calibration['results'][1])
                else: calibration['results'][0]['passed'] = False
                self.assertTrue(any('calibration' in reason for reason in self.failures(report)))

    def test_no_partial_skipped_or_unjudged_campaign_passes(self):
        for mutation in ('missing_case', 'unknown_case', 'skip', 'unjudged', 'missing_end_state'):
            with self.subTest(mutation=mutation):
                report = deepcopy(self.report)
                if mutation == 'missing_case': report['results'].pop()
                elif mutation == 'unknown_case': report['results'][0]['id'] = 'unknown'
                elif mutation == 'skip': report['results'][0]['status'] = 'skip'
                elif mutation == 'unjudged': report['results'][0]['judge_passed'] = False
                else: report['results'][0]['observation'].pop('world_after')
                self.assertTrue(self.failures(report))


if __name__ == '__main__': unittest.main()
