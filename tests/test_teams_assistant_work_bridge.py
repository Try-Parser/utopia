"""Shared owner-work policy and its unchanged outcome boundaries."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.behavior import owner_activity_policy
from teams_assistant.knowledge import Source
from teams_assistant.provider import ProviderError

ACTIVITY = Source('activity-owner', 'WEB: reported work', 'Reported activity only.', '', 'activity')


class WorkBridgeContractTests(unittest.TestCase):
    def vectors(self):
        raw = (ROOT / 'apps/teams-assistant/work-bridge.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         '5b00ec10ce8c6a827cef7cf0b5d54f67a1a00aa24d65748602c89582421a6533')
        return json.loads(raw)

    def test_shared_owner_voice_and_evidence_policy(self):
        self.assertEqual(owner_activity_policy(), self.vectors()['policy'])

if __name__ == '__main__':
    unittest.main()
