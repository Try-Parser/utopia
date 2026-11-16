"""Shared checked-model proposal policy, budgets and pinned golden vectors."""
import hashlib
import json
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.model_proposals import RecoveryBudget, decision


class ModelProposalPolicyTests(unittest.TestCase):
    def test_checksum_and_all_shared_vectors(self):
        path = ROOT / 'apps/teams-assistant/model-proposals.contract.json'
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), 'cbfe10affee334f0f78299abf92619569b2df281d50bf562935c2ee903d92094')
        contract = json.loads(path.read_text())
        self.assertEqual(len(contract['vectors']), 52)
        for vector in contract['vectors']:
            with self.subTest(vector=vector['name']):
                self.assertEqual(decision(**vector['input']), vector['expected'])

    def test_one_token_is_shared_between_transport_and_format(self):
        clock = [100.0]
        budget = RecoveryBudget(30, clock=lambda: clock[0])
        self.assertEqual(budget.take('transport', 'transport_timeout', verified_empty_tools=True,
                                     cleanup_complete=True), 'repeat_same_inference')
        self.assertEqual(budget.take('readonly_final', 'final_json', verified_empty_tools=True,
                                     final_candidate=True), 'fail')
        clock[0] = 120.0
        self.assertEqual(budget.remaining(), 10)
        clock[0] = 131.0
        self.assertEqual(budget.remaining(), 0)
        self.assertEqual(budget.deadline, 130)

    def test_rejected_fault_does_not_consume_a_token_or_extend_deadline(self):
        budget = RecoveryBudget(20, clock=lambda: 10.0)
        self.assertEqual(budget.take('readonly_final', 'protected_final', verified_empty_tools=True,
                                     final_candidate=True), 'fail')
        self.assertEqual(budget.used, 0)
        self.assertEqual(budget.deadline, 30)

    def test_invalid_and_nonfinite_budgets_are_restrictive(self):
        for seconds in (True, 0, -1, '30', math.nan, math.inf):
            with self.subTest(seconds=seconds):
                with self.assertRaises(ValueError):
                    RecoveryBudget(seconds)
                self.assertEqual(decision('transport', 'transport_timeout', 0, True, True, False, seconds), 'fail')


if __name__ == '__main__':
    unittest.main()
