"""Jarvis sections 0 and 1: truthful stop, offline-gap report and owner briefings (offline)."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from jarvis_harness import OWNER, SAM, JarvisCase, apierror, at
from teams_assistant import briefing, desktop_supervisor, engine_rows, owner_inbox
from teams_assistant.desktop_settings import quit_status

RUNNING = {'state': 'running', 'pending_recovery': 0, 'pending_events': 0}


def local_epoch(hour, minute=0, day=14):
    return datetime(2026, 12, day, hour, minute).timestamp()   # Machine-local time, like the worker.


class BriefingTests(JarvisCase):
    def setUp(self):
        super().setUp()
        self.now = local_epoch(6, 0)
        self.owner_says('hello')                    # Remembers the owner chat (M6).
        self.briefings = briefing.Briefings(self.worker)

    def to_owner(self):
        return [text for chat, text in self.graph.posted if chat == 'chat' and text not in ('Noted.',)]

    def slot(self, key):
        return self.store.get(key)

    def coworker_not_sent(self, minutes_ago=15, source='w1'):
        created = at(self.now - minutes_ago * 60)
        self.store.ingest('chat:samchat', created, [{'id': source, 'sender': SAM, 'sender_name': 'Sam Rivera',
                          'question': 'Can you review my pull request?', 'created': created,
                          'destination': {'kind': 'chat', 'chat_id': 'samchat'}, 'source_revision': 'r',
                          'parent_key': None, 'parent_known': False}])
        key = self.store.db.execute('SELECT key FROM messages WHERE source_id=?', (source,)).fetchone()[0]
        self.store.update(key, 'rejected', last_error='Recipient membership no longer permitted (member_guest)')

    def test_owner_chat_is_remembered_from_a_fresh_private_turn(self):
        self.assertEqual(owner_inbox.owner_chat(self.store), {'chat_id': 'chat', 'alias': OWNER, 'name': 'Owner Alias'})

    def test_morning_briefing_once_per_date_after_catch_up(self):
        self.now = local_epoch(7, 5)
        self.assertIsNone(self.briefings.step({**RUNNING, 'pending_recovery': 2}, self.now))   # M2: catch-up first.
        key = self.briefings.step(RUNNING, self.now)
        self.assertEqual(key, 'briefing:2026-12-14:A')
        self.assertEqual(self.slot(key)['state'], 'sent')
        self.assertEqual(self.to_owner(), [self.ai.briefing])
        (question, history, inputs), = [call for call in self.ai.tool_free if 'inbox_messages' in call[2]]
        self.assertEqual((list(history), sorted(inputs)), ([], ['inbox_messages']))
        self.now += 3600
        self.assertIsNone(self.briefings.step(RUNNING, self.now))
        self.assertEqual(len(self.to_owner()), 1)

    def test_an_approved_send_with_unknown_outcome_is_reported_never_resent(self):
        from teams_assistant import engine_rows
        engine_rows.insert(self.store, 'owner-send:k', 'chat:samchat', {'kind': 'chat', 'chat_id': 'samchat'}, 'me',
                           state='rejected', last_error=engine_rows.UNKNOWN_OUTCOME, reply='The build is fixed.')
        self.now = local_epoch(7, 5)
        self.briefings.step(RUNNING, self.now)
        text, = self.to_owner()
        self.assertIn('Outcome unknown for 1 message(s) you approved to send; they were not sent again.', text)   # L5
        self.assertNotIn(('samchat', 'The build is fixed.'), self.graph.posted)

    def test_no_morning_briefing_before_seven(self):
        self.assertIsNone(self.briefings.step(RUNNING, local_epoch(6, 59)))

    def test_a_failed_attempt_is_recorded_and_never_retried(self):
        self.now = local_epoch(7, 5)
        self.graph.fail_post = ('chat', apierror(status=500))
        key = self.briefings.step(RUNNING, self.now)
        self.assertEqual((self.slot(key)['state'], self.slot(key)['last_error']), ('rejected', 'Teams delivery failed (500)'))
        self.graph.fail_post = None
        for _ in range(3):
            self.now += 1
            self.assertIsNone(self.briefings.step(RUNNING, self.now))   # M3: one attempt per slot.
        self.assertEqual(len(self.graph.posted), 2)                    # 'Noted.' and the one failed attempt.

    def test_someone_waiting_gets_one_briefing_per_hour(self):
        busy = {**RUNNING, 'pending_events': 3}   # B needs no catch-up (and A, which does, stays out of the way).
        self.coworker_not_sent(minutes_ago=15)
        key = self.briefings.step(busy, self.now)
        self.assertEqual(key, 'briefing:2026-12-14:B:06')
        self.now += 1800
        self.coworker_not_sent(minutes_ago=11, source='w2')   # Written after that attempt: the hour still holds.
        self.assertIsNone(self.briefings.step(busy, self.now))
        self.now += 1900
        self.coworker_not_sent(minutes_ago=12, source='w3')
        self.assertEqual(self.briefings.step(busy, self.now), 'briefing:2026-12-14:B:07')

    def test_a_coworker_row_under_ten_minutes_old_waits(self):
        self.coworker_not_sent(minutes_ago=5)
        self.assertIsNone(self.briefings.step(RUNNING, self.now))

    def test_a_chat_that_is_no_longer_private_gets_nothing(self):
        self.now = local_epoch(7, 5)
        self.graph.people['chat'] = ['me', OWNER, SAM]
        key = self.briefings.step(RUNNING, self.now)
        self.assertEqual((self.slot(key)['state'], self.slot(key)['last_error']), ('rejected', briefing.NOT_CONFIRMED))
        self.assertEqual(self.to_owner(), [])

    def test_setting_off_or_busy_lanes_mean_no_briefing(self):
        self.now = local_epoch(7, 5)
        self.worker.behavior = {**self.worker.behavior, 'owner_briefings': False}
        self.assertIsNone(self.briefings.step(RUNNING, self.now))
        self.worker.behavior = {**self.worker.behavior, 'owner_briefings': True}
        self.worker.lanes.waiting['x'] = object()
        self.assertIsNone(self.briefings.step(RUNNING, self.now))
        self.worker.lanes.waiting.clear()
        self.assertIsNotNone(self.briefings.step(RUNNING, self.now))

    def test_a_secret_in_the_briefing_is_never_sent(self):
        self.now = local_epoch(7, 5)
        self.ai.briefing = 'Sam shared sk-' + 'x' * 30
        key = self.briefings.step(RUNNING, self.now)
        self.assertEqual(self.slot(key)['state'], 'rejected')
        self.assertEqual(self.to_owner(), [])

    def test_offline_gap_is_reported_after_catch_up_and_merges_the_morning(self):
        root = Path(self.temp.name)
        stopped = local_epoch(5, 0)
        (root / 'status.json').write_text(json.dumps({'pid': 7, 'running': False, 'stopped_at': at(stopped),
                                                      'stopped_by': 'quit'}), encoding='utf-8')
        self.now = local_epoch(8, 0)
        self.assertIsNotNone(briefing.record_offline_gap(root, self.store, at(self.now)))
        self.assertIsNone(self.briefings.step({**RUNNING, 'pending_recovery': 1}, self.now))
        key = self.briefings.step(RUNNING, self.now)
        self.assertTrue(key.startswith('briefing:offline:'))
        text, = self.to_owner()
        self.assertTrue(text.startswith('I was offline from 2026-12-14 05:00 to 2026-12-14 08:00 (Quit).'))
        self.assertIsNone(self.store.get_meta(briefing.GAP_KEY))
        self.assertEqual(self.slot('briefing:2026-12-14:A')['last_error'], briefing.MERGED)
        self.now += 60
        self.assertIsNone(self.briefings.step(RUNNING, self.now))

    def test_a_short_gap_is_not_reported_and_a_silent_stop_says_so(self):
        root = Path(self.temp.name)
        (root / 'status.json').write_text(json.dumps({'pid': 7, 'running': True}), encoding='utf-8')
        written = (root / 'status.json').stat().st_mtime
        self.assertIsNone(briefing.record_offline_gap(root, self.store, at(written + 600)))
        value = json.loads(briefing.record_offline_gap(root, self.store, at(written + 7200)))
        self.assertEqual(value['how'], briefing.UNSAID)

    def test_no_b_right_after_a_morning_briefing_read_the_same_window(self):
        self.coworker_not_sent(minutes_ago=-30)            # 06:30: rejected, already inside the 07:05 morning read.
        self.now = local_epoch(7, 5)
        self.assertEqual(self.briefings.step(RUNNING, self.now), 'briefing:2026-12-14:A')
        self.now += 1
        self.assertIsNone(self.briefings.step(RUNNING, self.now))   # M1: the B floor is the last attempt of any kind.
        self.assertEqual(len(self.to_owner()), 1)

    def test_no_b_right_after_an_offline_summary(self):
        root = Path(self.temp.name)
        (root / 'status.json').write_text(json.dumps({'stopped_at': at(local_epoch(5, 0)), 'stopped_by': 'quit'}), encoding='utf-8')
        self.coworker_not_sent(minutes_ago=-30)
        self.now = local_epoch(8, 0)
        briefing.record_offline_gap(root, self.store, at(self.now))
        self.assertTrue(self.briefings.step(RUNNING, self.now).startswith('briefing:offline:'))
        self.now += 1
        self.assertIsNone(self.briefings.step(RUNNING, self.now))
        self.assertEqual(len(self.to_owner()), 1)

    def test_hidden_characters_in_a_briefing_hold_it(self):
        self.ai.briefing = 'Sam is waiting.\U000E0049\u200b\u202e'
        self.now = local_epoch(7, 5)
        key = self.briefings.step(RUNNING, self.now)
        self.assertEqual((self.slot(key)['state'], self.slot(key)['last_error']), ('rejected', briefing.HELD))
        self.assertEqual(self.to_owner(), [])

    def test_a_reconnect_inside_two_minutes_waits_for_catch_up_again(self):
        self.assertIsNone(self.briefings.step(RUNNING, local_epoch(6, 59)))        # Caught up before seven.
        self.assertIsNone(self.briefings.step({**RUNNING, 'pending_recovery': 3}, local_epoch(7, 0)))   # L1
        self.assertEqual(self.briefings.step(RUNNING, local_epoch(7, 1)), 'briefing:2026-12-14:A')

    def test_an_unknown_send_settled_inside_the_window_is_reported(self):
        self.now = local_epoch(6, 0, day=12)                                         # Created two days earlier.
        engine_rows.insert(self.store, 'owner-send:k', 'chat:samchat', {'kind': 'chat', 'chat_id': 'samchat'}, 'me',
                           state='sending', reply='The build is fixed.')
        self.now = local_epoch(6, 30)
        self.store.update('owner-send:k', 'rejected', last_error=engine_rows.UNKNOWN_OUTCOME)   # L2: settled today.
        self.now = local_epoch(7, 5)
        self.briefings.step(RUNNING, self.now)
        text, = self.to_owner()
        self.assertIn('Outcome unknown for 1 message(s)', text)

    def test_two_unreported_gaps_lead_with_the_newest_and_read_from_the_first(self):
        root = Path(self.temp.name)
        status = root / 'status.json'
        status.write_text(json.dumps({'stopped_at': at(local_epoch(5, 0)), 'stopped_by': 'quit'}), encoding='utf-8')
        briefing.record_offline_gap(root, self.store, at(local_epoch(6, 0)))      # Never briefed (quit before catch-up).
        status.write_text(json.dumps({'stopped_at': at(local_epoch(9, 0)), 'stopped_by': 'pause'}), encoding='utf-8')
        self.now = local_epoch(10, 0)
        briefing.record_offline_gap(root, self.store, at(self.now))
        self.briefings.step(RUNNING, self.now)
        text, = self.to_owner()
        self.assertTrue(text.startswith('I was offline from 2026-12-14 09:00 to 2026-12-14 10:00 (Pause).'))   # L3
        question = [call[0] for call in self.ai.tool_free if 'inbox_messages' in call[2]][-1]
        self.assertIn('since 2026-12-14 05:00', question)

    def test_the_quit_line_promises_a_summary_only_when_briefings_are_on(self):
        on = quit_status({'settings': {'reply_behavior': {'owner_briefings': True}}})
        off = quit_status({'settings': {'reply_behavior': {'owner_briefings': False}}})
        self.assertIn('summary', on)
        self.assertNotIn('summary', off)
        self.assertTrue(off.startswith('Stopping'))
        self.assertIn('summary', quit_status(None))                                  # Default on, as the worker reads it.


class StoppedStatusTests(unittest.TestCase):
    """Section 0 (a), L2: the desktop says stopped for the worker it ended, and only for that worker."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.status = root / 'status.json'
        config = {'client_id': '11111111-2222-4333-8444-555555555555', 'tenant_id': '66666666-7777-4888-8999-000000000000'}
        self.controller = type('Controller', (), {'path': root / 'config.json', 'clock': staticmethod(lambda: 1.8e9),
                                                  '_config': lambda self: config})()

    def write(self, pid):
        self.status.write_text(json.dumps({'pid': pid, 'running': True, 'state': 'listening'}), encoding='utf-8')

    def test_quit_and_pause_are_recorded_for_the_ended_worker(self):
        self.write(41)
        self.assertTrue(desktop_supervisor._stopped_status(self.controller, 41))
        value = json.loads(self.status.read_text(encoding='utf-8'))
        self.assertEqual((value['running'], value['state'], value['stopped_by']), (False, 'stopped', 'quit'))
        self.write(41)
        with patch.object(desktop_supervisor, 'owner_paused', return_value=True):
            desktop_supervisor._stopped_status(self.controller, 41)
        self.assertEqual(json.loads(self.status.read_text(encoding='utf-8'))['stopped_by'], 'pause')

    def test_another_workers_status_is_left_alone(self):
        self.write(99)
        self.assertFalse(desktop_supervisor._stopped_status(self.controller, 41))
        self.assertTrue(json.loads(self.status.read_text(encoding='utf-8'))['running'])


if __name__ == '__main__':
    unittest.main()
