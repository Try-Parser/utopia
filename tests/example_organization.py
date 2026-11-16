"""The neutral example organization the tests run under; importing it installs the profile for the process.

The repository ships no organization data, so tests exercise the organization-specific paths (hosts, Bitbucket
workspace, people, environments, Jira fields) through tests/fixtures/example-organization.json. Every test
module that needs them imports this module; all install the same profile, so test order does not matter.
"""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from teams_assistant import org_profile  # noqa: E402

CONFIG = json.loads((ROOT / 'tests/fixtures/example-organization.json').read_text(encoding='utf-8'))
PROFILE = org_profile.OrganizationProfile.from_config(CONFIG)
org_profile.install(PROFILE)


def config(**sections):
    """A deep copy of the example organization sections, merged with the given top-level sections."""
    return {**json.loads(json.dumps(CONFIG)), **sections}
