"""Owner preference boundaries and work-status intent, without providers/network."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.behavior import reply_behavior, behavior_prompt, is_daily_status, is_work_activity_request


class BehaviorTests(unittest.TestCase):
    def vectors(self):
        raw = (ROOT / 'apps/teams-assistant/behavior.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         '298f3f2268eda151628dc48935e53fe6eb464abc5509f691db25c2f11827d52f')
        return json.loads(raw)

    def test_defaults_and_fixed_work_status_vectors(self):
        vectors = self.vectors()
        self.assertEqual(reply_behavior({}), vectors['defaults'])
        for vector in vectors['daily_status']:
            with self.subTest(vector=vector):
                self.assertEqual(is_daily_status(vector['question']), vector['expected'])

    def test_current_activity_and_legacy_custom_acknowledgement(self):
        for vector in self.vectors()['work_activity']:
            with self.subTest(vector=vector):
                self.assertEqual(is_work_activity_request(vector['question']), vector['expected'])
        self.assertEqual(reply_behavior({'reply_behavior': {'acknowledgement_text': 'Checking the ticket now.'}})['acknowledgement_mode'], 'fixed')
        self.assertEqual(reply_behavior({'reply_behavior': {'acknowledgement_text': 'Let me check that for you.'}})['acknowledgement_mode'], 'natural')

    def test_invalid_controls_and_teaching_shapes_rejected(self):
        for value in self.vectors()['invalid']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                reply_behavior({'reply_behavior': value})
        for value in ({'instructions': '\x00bad'}, {'memory_turns': True},
                      {'acknowledgement_delay': 1.5}, {'work_folders': ['https://example.test']},
                      {'work_folders': ['\\\\server\\share']}, {'instructions': 'x' * 4001}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                reply_behavior({'reply_behavior': value})

    def test_legacy_timing_and_independent_defaults_preserved(self):
        self.assertEqual(reply_behavior({'progress_delay_seconds': 3})['acknowledgement_delay'], 3)
        self.assertEqual(reply_behavior({'progress_delay_seconds': 3,
            'reply_behavior': {'acknowledgement_delay': 5}})['acknowledgement_delay'], 5)
        first = reply_behavior({})
        first['examples'].append({'incoming': 'x', 'preferred_reply': 'y'})
        first['work_folders'].append('/work')
        self.assertEqual(reply_behavior({})['examples'], [])
        self.assertEqual(reply_behavior({})['work_folders'], [])

    def test_capability_switches_are_explicit_strict_booleans_and_default_to_research(self):
        defaults = reply_behavior({})
        for key in ('web_research', 'jira_comments'):
            self.assertTrue(defaults[key])
        for key in ('code_edits', 'project_checks'):
            self.assertFalse(defaults[key])
        for key in ('web_research', 'jira_comments', 'code_edits', 'project_checks'):
            self.assertEqual(reply_behavior({'reply_behavior': {key: not defaults[key]}})[key], not defaults[key])
            for invalid in (0, 1, 'true', None):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ValueError):
                    reply_behavior({'reply_behavior': {key: invalid}})

    def test_role_personality_and_permissions_remain_separate(self):
        value = {'role': 'Senior engineer and release coordinator', 'tone': 'direct',
                 'instructions': 'Use a friendly tone and explain findings clearly.',
                 'web_research': False, 'jira_comments': False,
                 'code_edits': True, 'project_checks': True,
                 'work_folders': ['/work/selected-project']}
        normalized = reply_behavior({'reply_behavior': value})
        self.assertEqual(normalized['role'], value['role'])
        self.assertEqual(normalized['work_folders'], ['/work/selected-project'])
        prompt = behavior_prompt({'reply_behavior': value})
        self.assertIn(value['instructions'], prompt)
        for key in ('code_edits', 'project_checks', 'web_research', 'jira_comments'):
            self.assertNotIn(key, prompt)
        self.assertNotIn('/work/selected-project', prompt)

    def test_teaching_is_voice_only_and_local_paths_are_not_prompted(self):
        value = {'display_name': 'Sam', 'instructions': 'Answer the useful part first.',
                 'examples': [{'incoming': 'Hi', 'preferred_reply': 'Hey!'}],
                 'work_folders': ['/private/work']}
        normalized = reply_behavior({'reply_behavior': value})
        self.assertEqual(normalized['work_folders'], ['/private/work'])
        prompt = behavior_prompt({'reply_behavior': value})
        self.assertIn('Sam', prompt)
        self.assertIn('not evidence', prompt)
        self.assertIn('fixed privacy', prompt)
        self.assertNotIn('/private/work', prompt)


if __name__ == '__main__':
    unittest.main()
