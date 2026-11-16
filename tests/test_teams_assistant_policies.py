"""Owner investigation policy: name the environment (ask when missing), acknowledge or file proven tickets."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import policies
from teams_assistant.behavior import reply_behavior
from teams_assistant.provider import LocalAI
import test_teams_assistant_provider as provider_tests
from test_teams_assistant_provider import Registry
from test_teams_assistant_provider import SequenceRunner


class EnvironmentTests(unittest.TestCase):
    def test_environment_extraction(self):
        for text, expected in (('test it on stage1 please', 'stage1'), ('repro sa https://stage12.example.org/login', 'stage12'),
                               ('check on localhost:5173', 'local'), ('run it in docker', 'local'), ('try it locally', 'local'),
                               ('verify on RC', 'rc'), ('the release candidate build', 'rc'), ('release-candidate branch', 'rc'),
                               ('look at prod', 'prod'), ('production only', 'prod'), ('works on local, fails on stage1', 'local')):
            with self.subTest(text=text):
                self.assertEqual(policies.requested_environments(text)[0].name, expected)
        self.assertTrue(policies.requested_environments('in production')[0].read_only)
        self.assertFalse(policies.requested_environments('stage2')[0].read_only)
        for text in ('set the RC-Ready PRs field', 'www', 'source code', 'arc light', 'product page', '', None):
            with self.subTest(text=text):
                self.assertEqual(policies.requested_environments(text), ())
        self.assertEqual([item.name for item in policies.requested_environments('fails on stage1 and prod')], ['stage1', 'prod'])

    def test_native_prompt_carries_environment_and_evidence_instructions(self):
        from teams_assistant.native_agent import native_work_rules
        rules = native_work_rules()
        self.assertIn(policies.investigation_environment_policy(), rules)
        self.assertIn('If none is stated, do not test', rules)
        self.assertIn('search Jira for an existing ticket first', rules)
        self.assertIn('ONLY when this run actually gathered proof', rules)
        self.assertIn('never close a ticket', rules)

class FakeProviderTests(unittest.TestCase):
    """The provider's own decision is checked against the policy with a fake model run (no CLI, no network)."""
    def investigate(self, question, value):
        fixture = provider_tests.LocalProviderTests('test_investigation_fails_over_only_when_no_owner_action_was_begun')
        self.addCleanup(fixture.doCleanups)
        runner = SequenceRunner(value)
        ai = LocalAI({'provider': 'claude'}, registry=Registry(), runner=runner)
        _, _, broker = fixture.investigation_fixture('claude')
        with patch('teams_assistant.investigation.Investigation', return_value=broker):
            result = ai.investigate(question, object())[0]
        trusted = runner.calls[-1][1]['input'].split('\nUNTRUSTED DATA:\n', 1)[0]
        runtime = json.loads(trusted.split('LOCAL RUNTIME (trusted calendar and tool metadata):\n', 1)[1])
        return result, runtime, trusted

class BehaviorFlagTests(unittest.TestCase):
    def test_issue_and_review_flags_default_on_and_are_validated(self):
        defaults = reply_behavior({})
        self.assertTrue(defaults['jira_issue_writes'])
        self.assertTrue(defaults['pr_reviews'])
        self.assertFalse(reply_behavior({'reply_behavior': {'pr_reviews': False}})['pr_reviews'])
        for key in ('jira_issue_writes', 'pr_reviews'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                reply_behavior({'reply_behavior': {key: 'true'}})


if __name__ == '__main__':
    unittest.main()
