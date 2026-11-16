"""Registration changes isolate credentials and history without moving old data."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.profiles import registration_key, state_directory


CLIENT = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
TENANT = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
OTHER = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'


class RegistrationProfilesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'config.json'
        self.config = {'client_id': CLIENT, 'tenant_id': TENANT}

    def test_identity_is_canonical_and_changes_with_either_uuid(self):
        expected = hashlib.sha256((CLIENT + ':' + TENANT).encode()).hexdigest()
        self.assertEqual(registration_key(self.config), expected)
        self.assertEqual(registration_key({'client_id': CLIENT.upper().replace('-', ''),
                                          'tenant_id': '{' + TENANT.upper() + '}'}), expected)
        self.assertNotEqual(registration_key({**self.config, 'client_id': OTHER}), expected)
        self.assertNotEqual(registration_key({**self.config, 'tenant_id': OTHER}), expected)

    def test_missing_anchor_keeps_legacy_location_and_ignores_state_dir(self):
        self.config['state_dir'] = '/foreign-state'
        self.assertEqual(state_directory(self.path, self.config), self.path.parent)
        self.assertFalse((self.path.parent / 'profiles').exists())

    def test_registration_switch_is_empty_and_switch_back_restores_original(self):
        original = self.path.parent / 'tokens.dpapi'
        original.write_bytes(b'fixture-encrypted-original')
        anchor = registration_key(self.config)
        changed = {**self.config, 'client_id': OTHER, 'legacy_registration': anchor}
        isolated = state_directory(self.path, changed)
        self.assertEqual(isolated, self.path.parent / 'profiles' / registration_key(changed))
        self.assertFalse(isolated.exists())
        self.assertEqual(original.read_bytes(), b'fixture-encrypted-original')
        self.assertEqual(state_directory(self.path, {**self.config, 'legacy_registration': anchor}), self.path.parent)

    def test_invalid_registration_or_anchor_never_becomes_a_storage_path(self):
        for bad in (None, '', '../other', 3, {}):
            with self.subTest(identity=bad), self.assertRaises(ValueError):
                registration_key({**self.config, 'client_id': bad})
        for bad in (None, '', '../other', 'A' * 64, 'a' * 63, 3, {}):
            with self.subTest(anchor=bad), self.assertRaises(ValueError):
                state_directory(self.path, {**self.config, 'legacy_registration': bad})

    def test_linked_profiles_root_or_identity_cannot_escape(self):
        anchor = registration_key(self.config)
        changed = {**self.config, 'client_id': OTHER, 'legacy_registration': anchor}
        profiles = self.path.parent / 'profiles'
        with tempfile.TemporaryDirectory() as outside:
            profiles.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):state_directory(self.path, changed)
            profiles.unlink()
            profiles.mkdir()
            (profiles / registration_key(changed)).symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):state_directory(self.path, changed)

    def test_file_cannot_substitute_for_profile_directory(self):
        changed = {**self.config, 'client_id': OTHER, 'legacy_registration': registration_key(self.config)}
        (self.path.parent / 'profiles').write_text('not a directory')
        with self.assertRaises(ValueError):state_directory(self.path, changed)


if __name__ == '__main__':unittest.main()
