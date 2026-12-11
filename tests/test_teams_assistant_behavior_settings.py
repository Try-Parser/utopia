"""Shared live-preference contract, without filesystem or provider operations."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.behavior_settings import behavior_revision, behavior_save_enabled, merge_behavior_settings, reply_length_guidance


class BehaviorSettingsContractTests(unittest.TestCase):
    def vectors(self):
        raw = (ROOT / 'apps/teams-assistant/behavior-update.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         'e469ffc133c97f2bfca6467e69cc6b5e3d145513dc43559b294fd9b461deb5ef')
        return json.loads(raw)

    def test_live_dirty_button_vectors(self):
        for case in self.vectors()['save_button_cases']:
            inputs = {key: value for key, value in case.items() if key != 'enabled'}
            with self.subTest(case=case):
                self.assertEqual(behavior_save_enabled(**inputs), case['enabled'])

    def test_behavior_patch_preserves_other_config_and_input_objects(self):
        config = {key: {'preserved': key} for key in self.vectors()['live_save']['preserved_keys']}
        before = json.dumps(config, sort_keys=True)
        candidate = merge_behavior_settings(config, {'length': 'detailed', 'instructions': 'Explain supported details.'})
        self.assertEqual(json.dumps(config, sort_keys=True), before)
        self.assertEqual(candidate['reply_behavior']['length'], 'detailed')
        self.assertEqual(candidate['reply_behavior_revision'], behavior_revision(candidate))
        self.assertEqual(set(candidate) - set(config), set(self.vectors()['live_save']['changed_keys']))
        for key in config:
            self.assertEqual(candidate[key], config[key])
        self.assertNotEqual(behavior_revision(candidate), behavior_revision({}))
        with self.assertRaises(ValueError):
            merge_behavior_settings(config, {'length': 'unlisted'})

    def test_a_partial_save_keeps_saved_settings_the_editor_does_not_show(self):
        config = {'reply_behavior': {'native_trigger_scope': 'owner_only', 'native_watched_repositories': ['web-api'],
                                     'length': 'short'}}
        candidate = merge_behavior_settings(config, {'length': 'detailed'})
        self.assertEqual(candidate['reply_behavior']['length'], 'detailed')
        self.assertEqual(candidate['reply_behavior']['native_trigger_scope'], 'owner_only')
        self.assertEqual(candidate['reply_behavior']['native_watched_repositories'], ['web-api'])
        unreadable = merge_behavior_settings({'reply_behavior': {'retired_or_unknown': 1}}, {'length': 'short'})
        self.assertEqual(unreadable['reply_behavior']['native_trigger_scope'], 'anyone')

    def test_each_length_has_explicit_distinct_guidance_and_detailed_keeps_evidence_limits(self):
        guides = [reply_length_guidance({'reply_behavior': {'length': value}})
                  for value in self.vectors()['lengths']]
        self.assertEqual(len(set(guides)), 3)
        self.assertIn('overrides', guides[2])
        self.assertIn('invent missing detail', guides[2])
        self.assertIn('simple greeting', guides[2])


if __name__ == '__main__':
    unittest.main()
