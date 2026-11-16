import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.resource_limits import resource_policy


class ResourceContractTests(unittest.TestCase):
    def test_runtime_policy_matches_versioned_contract(self):
        root = Path(__file__).resolve().parents[1]
        contract = json.loads((root / 'apps/teams-assistant/resources.contract.json').read_text())
        self.assertEqual(1, contract['version'])
        self.assertEqual(contract['policy'], resource_policy())


if __name__ == '__main__':
    unittest.main()
