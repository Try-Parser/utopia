"""Cosmetic state never creates work, and saved auth never exposes identity."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop_presence import CompanionPresence, PointerGesture, read_authentication
from teams_assistant.graph import OAuthClient


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.presence = CompanionPresence(clock=lambda: self.now)

    def test_refresh_does_not_keep_notification_or_character_awake(self):
        self.presence.notify('Connected', ('listening', 1))
        self.now += 6
        self.presence.notify('Connected', ('listening', 1))
        self.assertTrue(self.presence.state()['bubble_visible'])
        self.now += 2
        self.assertFalse(self.presence.state()['bubble_visible'])
        self.now += 40
        self.presence.notify('Connected', ('listening', 1))
        self.assertEqual(self.presence.state()['pose'], 'relax')
        self.presence.notify('New reply', ('sent', 2))
        self.assertEqual(self.presence.state()['pose'], 'idle')
        self.assertTrue(self.presence.state()['bubble_visible'])

    def test_work_holds_notification_then_completion_expires(self):
        self.presence.notify('Checking a ticket', 'working')
        self.presence.set_busy(True)
        self.now += 120
        self.presence.set_busy(True)
        self.assertEqual(self.presence.state()['pose'], 'idle')
        self.assertTrue(self.presence.state()['bubble_visible'])
        self.presence.set_busy(False)
        self.presence.notify('Finished', 'done')
        self.now += 8
        self.assertFalse(self.presence.state()['bubble_visible'])

    def test_poke_temporarily_overlays_work_without_losing_message(self):
        self.presence.notify('Still checking', 'work')
        self.presence.set_busy(True)
        self.presence.poke()
        self.assertEqual(self.presence.state()['pose'], 'poke')
        self.now += 2
        self.assertEqual(self.presence.state()['bubble_text'], 'Still checking')
        self.assertTrue(self.presence.state()['bubble_visible'])
        self.presence.set_busy(False)
        self.now += 46
        self.assertEqual(self.presence.state()['pose'], 'relax')
        self.presence.activity()
        self.assertEqual(self.presence.state()['pose'], 'idle')

    def test_returning_to_drag_origin_does_not_poke(self):
        pointer = PointerGesture()
        self.assertFalse(pointer.release(0, 0))
        pointer.begin(10, 10)
        pointer.move(30, 10)
        self.assertFalse(pointer.release(10, 10))
        pointer.begin(10, 10)
        self.assertTrue(pointer.release(12, 11))

    def test_cached_auth_status_is_local_safe_and_fail_closed(self):
        config = {'client_id': '11111111-1111-4111-8111-111111111111',
                  'tenant_id': '22222222-2222-4222-8222-222222222222'}
        with patch.object(OAuthClient, 'status', return_value={
                'signed_in': True, 'interactive_login_required': False,
                'expired': True, 'identity_id': 'must-not-leak', 'scopes': 'must-not-leak'}):
            self.assertEqual(read_authentication(config, Path('/tmp/synthetic')),
                             {'signed_in': True, 'interactive_login_required': False})
        self.assertEqual(read_authentication(config, Path('/tmp/nonexistent-synthetic')),
                         {'signed_in': False, 'interactive_login_required': True})
        self.assertEqual(read_authentication({}, Path('/tmp/synthetic')),
                         {'signed_in': False, 'interactive_login_required': True})


if __name__ == '__main__':
    unittest.main()
