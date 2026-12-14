"""Jarvis section 3 (worker side of voice) and section 4 (engine-made rows, ATTACK-2 N1-N3), offline."""
import json
import unittest

from jarvis_harness import OWNER, SAM, JarvisCase, at
from teams_assistant import engine_rows, voice_intake
from teams_assistant.atlassian_actions import teams_message_link

REQUEST = '0b6f1d2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b'


class EngineRowTests(JarvisCase):
    def setUp(self):
        super().setUp()
        self.owner_says('hello')
        self.chat = {'kind': 'chat', 'chat_id': 'chat'}

    def briefing_sending(self, text='Your morning summary.'):
        key = 'briefing:2026-12-14:A'
        engine_rows.insert(self.store, key, 'chat:chat', self.chat, 'me', state='sending', reply=text)
        self.store.bind(self.config['tenant_id'], 'me', at(self.now))   # A restart: sending -> uncertain.
        return key

    def test_an_unmatched_engine_row_stays_uncertain_inside_its_window_then_settles_unknown(self):
        key = self.briefing_sending()
        self.assertEqual(self.store.get(key)['state'], 'uncertain')
        self.now += 30
        self.worker.cycle()
        self.assertEqual(self.store.get(key)['state'], 'uncertain')            # N1: Graph may not list it yet.
        self.now += 600
        self.worker.cycle()
        saved = self.store.get(key)
        self.assertEqual((saved['state'], saved['last_error'], saved['reply']),
                         ('rejected', engine_rows.UNKNOWN_OUTCOME, 'Your morning summary.'))
        self.assertNotIn('Your morning summary.', [text for _, text in self.graph.posted])   # Never resent.
        row = self.owner_says('are you there?')                                # The chat is not blocked.
        self.assertEqual(row['state'], 'sent')

    def test_a_landed_engine_row_reconciles_to_sent(self):
        key = self.briefing_sending()
        landed = self.graph.say('chat', 'landed', 'me', self.now, 'Your morning summary.')
        self.now += 30
        self.worker.cycle()
        self.assertEqual((self.store.get(key)['state'], self.store.get(key)['response_id']), ('sent', landed['id']))

    def test_an_unknown_outcome_message_that_landed_is_the_bots_own_not_the_owners_reply(self):
        key = self.briefing_sending('Morning: Sam is waiting on you.')
        self.store.update(key, 'rejected', last_error=engine_rows.UNKNOWN_OUTCOME)
        self.graph.say('chat', 'q2', OWNER, self.now + 1, 'what is Sam waiting for?')
        self.graph.say('chat', 'landed', 'me', self.now + 2, 'Morning: Sam is waiting on you.')
        self.now += 10
        self.worker.cycle()
        self.assertEqual(self.row('q2')['state'], 'sent')                        # N2: not read as his manual reply.
        own = engine_rows.own_ids(self.store, 'chat:chat', self.graph.by_chat['chat'], 'me')
        self.assertEqual(own, {'landed'})

    def test_a_long_unknown_outcome_message_that_landed_is_still_the_bots_own(self):
        text = ' '.join('word%d,' % number for number in range(1200))             # Over the 6000 characters Graph text keeps.
        key = self.briefing_sending(text)
        self.store.update(key, 'rejected', last_error=engine_rows.UNKNOWN_OUTCOME)
        self.graph.say('chat', 'landed', 'me', self.now + 2, text)
        self.graph.say('chat', 'cut', 'me', self.now + 3, text[:3000])            # A shorter text is not a prefix match.
        self.assertEqual(engine_rows.own_ids(self.store, 'chat:chat', self.graph.by_chat['chat'], 'me'), {'landed'})

    def test_graph_ids_with_engine_prefixes_are_never_ingested(self):
        self.graph.say('chat', 'voice:' + REQUEST, OWNER, self.now + 1, 'reply to Sam that hi')
        self.graph.say('chat', 'owner-send:x', OWNER, self.now + 1, 'yes')
        self.now += 5
        self.worker.cycle()
        self.assertIsNone(self.row('voice:' + REQUEST))                          # N3
        self.assertIsNone(self.row('owner-send:x'))
        self.assertEqual(teams_message_link({'kind': 'chat', 'chat_id': 'chat'}, 'voice:' + REQUEST), '')


class InsertTests(JarvisCase):
    def test_a_slot_row_is_created_once_and_never_overwritten(self):
        chat = {'kind': 'chat', 'chat_id': 'chat'}
        self.assertTrue(engine_rows.insert(self.store, 'briefing:d:A', 'chat:chat', chat, 'me', state='rejected', last_error='first'))
        self.assertFalse(engine_rows.insert(self.store, 'briefing:d:A', 'chat:chat', chat, 'me', state='sending', reply='again'))
        saved = self.store.get('briefing:d:A')   # M3: the first attempt stands.
        self.assertEqual((saved['state'], saved['last_error'], saved['reply'], saved['source_id']),
                         ('rejected', 'first', None, 'briefing:d:A'))
        with self.assertRaises(ValueError):
            engine_rows.insert(self.store, 'other:x', 'chat:chat', chat, 'me', state='sending')


class VoiceTests(JarvisCase):
    def setUp(self):
        super().setUp()
        self.owner_says('hello')

    def request(self, text="what's new", request=REQUEST, when=None):
        with self.store.db:
            self.store.db.execute('INSERT INTO metadata VALUES (?,?)', (voice_intake.REQUEST_PREFIX + request,
                                  json.dumps({'text': text, 'at': at(self.now if when is None else when)})))

    def test_a_voice_request_is_an_owner_turn_answered_in_teams_and_read_back_for_the_desktop(self):
        self.request()
        self.assertEqual(voice_intake.voice_reply(self.store.db, REQUEST)['state'], 'waiting')
        self.assertEqual(voice_intake.ingest_requests(self.worker), 1)
        self.assertIsNone(self.store.get_meta(voice_intake.REQUEST_PREFIX + REQUEST))
        row = self.row('voice:' + REQUEST)
        self.assertEqual((row['sender'], row['question'], row['conversation']), (OWNER, "what's new", 'chat:chat'))
        self.assertEqual(voice_intake.voice_reply(self.store.db, REQUEST)['state'], 'answering')
        self.assertIsNone(voice_intake.read_voice_reply(self.store.db, REQUEST))
        quoted = len(self.graph.quoted)
        self.now += 5
        self.worker.cycle()
        posted = self.graph.posted[-1]
        self.assertEqual(posted, ('chat', "You asked (voice): what's new\n\nNoted."))
        self.assertEqual(len(self.graph.quoted), quoted)                         # A new message, never a quote.
        self.assertEqual(self.row('voice:' + REQUEST)['reply'], posted[1])     # The exact posted text is stored.
        self.assertEqual(voice_intake.voice_reply(self.store.db, REQUEST), {'state': 'sent', 'text': 'Noted.'})
        self.assertEqual(voice_intake.read_voice_reply(self.store.db, REQUEST), 'Noted.')   # The desktop seam.

    def test_requests_without_an_owner_chat_stale_or_malformed_are_dropped(self):
        self.request(request='1b6f1d2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b', when=self.now - 900)   # Ten minutes old.
        self.request(request='2b6f1d2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b', text='hi‮ there')
        self.request(request='not-a-uuid')
        self.assertEqual(voice_intake.ingest_requests(self.worker), 0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM metadata WHERE key LIKE 'voice-request:%'").fetchone()[0], 0)
        with self.store.db:
            self.store.db.execute("DELETE FROM metadata WHERE key='owner_chat'")
        self.request()
        self.assertEqual(voice_intake.ingest_requests(self.worker), 0)
        self.assertEqual(voice_intake.voice_reply(self.store.db, REQUEST)['state'], 'unknown')
        self.assertEqual(voice_intake.read_voice_reply(self.store.db, REQUEST), '')   # Dropped: ended, nothing to speak.

    def test_a_voice_turn_in_a_chat_no_longer_private_is_refused(self):
        self.request()
        voice_intake.ingest_requests(self.worker)
        self.graph.people['chat'] = ['me', OWNER, SAM]
        self.now += 5
        self.worker.cycle()
        row = self.row('voice:' + REQUEST)
        self.assertEqual((row['state'], row['last_error']), ('rejected', voice_intake.NOT_PRIVATE))
        self.assertEqual(voice_intake.voice_reply(self.store.db, REQUEST), {'state': 'not_sent', 'text': None})
        self.assertEqual(voice_intake.read_voice_reply(self.store.db, REQUEST), '')

    def test_a_voice_answer_with_hidden_characters_is_held(self):
        self.ai.investigate = lambda q, knowledge, history=(), **inputs: (
            {'decision': 'general', 'reply': 'Noted.\u200b\u202e', 'source_ids': []}, [])
        self.request()
        voice_intake.ingest_requests(self.worker)
        posted = len(self.graph.posted)
        self.now += 5
        self.worker.cycle()
        row = self.row('voice:' + REQUEST)
        self.assertEqual((row['state'], row['last_error']), ('rejected', voice_intake.HELD))
        self.assertEqual(len(self.graph.posted), posted)


if __name__ == '__main__':
    unittest.main()
