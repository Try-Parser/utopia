"""The worker finds a missing owner chat itself from fresh Graph (voice and briefings need it after an install)."""
from contextlib import redirect_stdout
import io
import json
import unittest

from jarvis_harness import LEE, OWNER, SAM, JarvisCase, apierror, at
from teams_assistant import briefing, owner_inbox, voice_intake

RUNNING = {'state': 'running', 'pending_recovery': 0, 'pending_events': 0}
REQUEST = '0b6a4d1e-2c3f-4a5b-9c6d-7e8f9a0b1c2d'


class OwnerChatFindTests(JarvisCase):
    def setUp(self):
        super().setUp()
        self.briefings = briefing.Briefings(self.worker)
        self.chat_reads = 0
        listed = self.graph.chats

        def counted():
            self.chat_reads += 1
            return listed()
        self.graph.chats = counted

    def find(self):
        out = io.StringIO()
        with redirect_stdout(out):
            outcome = self.briefings.find_owner_chat(self.now)
        return outcome, out.getvalue()

    def remembered(self):
        return owner_inbox.owner_chat(self.store)

    def assert_log_has_no_ids(self, log):
        for identity in (OWNER, SAM, LEE, 'chat2', 'samchat'):
            self.assertNotIn(identity, log)

    def test_one_matching_chat_is_written_through_note_owner_chat(self):
        outcome, log = self.find()
        self.assertEqual(outcome, 'found')
        self.assertEqual(self.remembered(), {'chat_id': 'chat', 'alias': OWNER, 'name': ''})
        self.assertEqual(log.count('\n'), 1)
        self.assert_log_has_no_ids(log)
        self.assertIsNone(self.find()[0])           # Remembered: no second search.
        self.assertEqual(self.chat_reads, 1)

    def test_a_group_chat_with_only_the_owner_accounts_is_not_the_owner_chat(self):
        self.graph.types['chat'] = 'group'
        self.assertEqual(self.find()[0], 'none')
        self.assertIsNone(self.remembered())

    def test_a_chat_with_a_third_member_is_not_the_owner_chat(self):
        self.graph.people['chat'] = ['me', OWNER, SAM]
        outcome, log = self.find()
        self.assertEqual(outcome, 'none')
        self.assertIsNone(self.remembered())
        self.assertEqual(log.count('\n'), 1)
        self.assert_log_has_no_ids(log)

    def test_two_matching_chats_write_nothing(self):
        self.worker.behavior = {**self.worker.behavior, 'native_owner_user_ids': [OWNER, LEE]}
        self.graph.types['chat2'], self.graph.people['chat2'] = 'oneOnOne', ['me', LEE]
        outcome, log = self.find()
        self.assertEqual(outcome, 'several')
        self.assertIsNone(self.remembered())
        self.assert_log_has_no_ids(log)

    def test_a_graph_failure_writes_nothing_and_is_retried_at_a_later_need(self):
        listed = self.graph.chats

        def failing():
            raise apierror(status=503)
        self.graph.chats = failing
        outcome, log = self.find()
        self.assertEqual((outcome, self.remembered()), ('unavailable', None))
        self.assertEqual(log.count('\n'), 1)
        self.graph.chats = listed
        self.now += briefing.FIND_SECONDS - 1
        self.assertIsNone(self.find()[0])             # Not every pass: one search per FIND_SECONDS.
        self.assertEqual(self.chat_reads, 0)
        self.now += 1
        self.assertEqual(self.find()[0], 'found')
        self.assertEqual(self.remembered()['chat_id'], 'chat')

    def test_one_failed_member_read_writes_nothing(self):
        self.graph.types['chat2'], self.graph.people['chat2'] = 'oneOnOne', ['me', LEE]
        members = self.graph.members

        def failing(chat):
            if chat == 'chat2':
                raise apierror(status=500)
            return members(chat)
        self.graph.members = failing
        self.assertEqual(self.find()[0], 'unavailable')
        self.assertIsNone(self.remembered())

    def test_an_existing_value_is_kept_and_no_search_runs(self):
        self.owner_says('hello')
        self.chat_reads = 0
        before = self.store.get_meta(owner_inbox.OWNER_CHAT)
        self.graph.types['chat2'], self.graph.people['chat2'] = 'oneOnOne', ['me', OWNER]
        self.graph.types.pop('chat')
        self.assertIsNone(self.find()[0])
        self.assertEqual(self.store.get_meta(owner_inbox.OWNER_CHAT), before)
        self.assertEqual(self.chat_reads, 0)

    def test_the_first_worker_pass_finds_it_before_a_waiting_voice_request(self):
        with self.store.db:
            self.store.db.execute('INSERT INTO metadata(key,value) VALUES (?,?)', (
                voice_intake.REQUEST_PREFIX + REQUEST, json.dumps({'text': 'What is waiting for me?', 'at': at(self.now)})))
        with redirect_stdout(io.StringIO()):
            briefing.worker_pass(self.briefings, RUNNING)
        self.assertEqual(self.remembered()['chat_id'], 'chat')
        self.assertIsNotNone(self.row(voice_intake.SOURCE_PREFIX + REQUEST))
        self.assertNotIn('owner_chat', self.worker.errors)


if __name__ == '__main__':
    unittest.main()
