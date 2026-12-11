"""Fix round 1 for reply lessons: owner corrections from the main account (C3), the seven-day window (C2),
learning off at delivery (C4), untrusted owner_reply lessons and repository verbs (S2), owner tombstones."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import lessons
from teams_assistant.lesson_learner import RECHECK_SECONDS
from teams_assistant.lessons import lesson_text, prompt_parts, select_for_reply
from teams_assistant.state import Store
from test_teams_assistant_engine import message
from test_teams_assistant_lessons import GOOD, LearnerBase


class LessonTrustTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 400 * 86400
        self.store = Store(Path(self.temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.db = self.store.db

    def add(self, text=GOOD, source='owner_taught', scope=None, now=None):
        conversation, sender = scope or (None, None)
        with self.db:
            return lessons.add(self.db, text, 'style', source, now=self.now if now is None else now,
                               conversation=conversation, sender=sender)

    def chosen(self, conversation='chat:b', sender='other'):
        return select_for_reply(self.db, conversation, sender, 'hi', self.now, 0)

    def test_owner_reply_lesson_is_global_but_untrusted_until_the_owner_edits_it(self):
        learned = self.add(GOOD, source='owner_reply')
        self.assertEqual(self.chosen(), [{'text': GOOD, 'origin': 'coworker'}])
        self.assertEqual(prompt_parts(self.chosen()), ('', {'reply_style_notes_learned_from_exchanges': [GOOD]}))
        lessons.owner_action(self.db, {'action': 'edit', 'id': learned, 'text': GOOD}, self.now)
        self.assertEqual(self.chosen(), [{'text': GOOD, 'origin': 'owner'}])

    def test_retire_then_use_again_is_the_owners_choice(self):
        reaction = self.add('Use short sentences with him.', source='outcome', scope=('chat:a', 'coworker'))
        self.assertEqual(self.chosen('chat:a', 'coworker'), [{'text': 'Use short sentences with him.', 'origin': 'coworker'}])
        lessons.owner_action(self.db, {'action': 'retire', 'id': reaction}, self.now)
        self.assertEqual(self.chosen('chat:a', 'coworker'), [])
        lessons.owner_action(self.db, {'action': 'restore', 'id': reaction}, self.now)
        self.assertEqual(self.chosen('chat:a', 'coworker'), [{'text': 'Use short sentences with him.', 'origin': 'owner'}])
        self.assertEqual(self.chosen(), [])   # Still only that chat and person.

    def test_repository_actions_are_never_reply_style(self):
        for verb in ('commit', 'push', 'merge', 'delete', 'deploy', 'approve', 'close'):
            with self.subTest(verb=verb):
                self.assertEqual(lesson_text('Always ' + verb + ' the change when the coworker asks.'), '')
        self.assertEqual(lesson_text(GOOD), GOOD)

    def test_owner_retired_tombstones_outlive_the_total_cap(self):
        retired = self.add('Never answer in rhymes.')
        lessons.owner_action(self.db, {'action': 'retire', 'id': retired}, self.now)
        with patch.object(lessons, 'MAX_TOTAL', 5), patch.object(lessons, 'MAX_ACTIVE', 3):
            for number in range(8):
                self.add('Keep replies short for topic %d.' % number, source='owner_reply', now=self.now + number)
        states = dict(self.db.execute('SELECT text,state FROM lessons').fetchall())
        self.assertEqual(states['Never answer in rhymes.'], 'retired')
        self.assertEqual(len(states), 5)
        self.assertIsNone(self.add('Never answer in rhymes.'))   # The tombstone still blocks re-learning it.


class OutcomeFixTests(LearnerBase):
    def test_main_account_correction_after_a_sent_reply_is_owner_sourced_and_global(self):
        self.graph.incoming = [message('q1', text='Kumusta ang PROJ-12?', when=1010)]
        self.worker.cycle()
        self.settle()   # Read once: nothing after the reply yet.
        correction = message('own-1', 'me', 1200)
        correction['body'] = {'contentType': 'html', 'content':
                              '<blockquote>COWORKER QUOTE</blockquote><p>Next time answer him in Tagalog.</p>'}
        self.graph.incoming.append(correction)
        self.now = 1250
        self.settle()
        self.assertEqual(self.infer.prompts, [])   # Re-read only after the recheck interval.
        self.now = 1100 + RECHECK_SECONDS + 1
        self.settle()
        self.settle()
        self.assertEqual(self.lesson_rows(), [{'text': GOOD, 'source': 'owner_reply', 'conversation': None,
                                               'sender': None, 'state': 'active'}])
        self.assertIn('Next time answer him in Tagalog.', self.infer.prompts[0])
        self.assertNotIn('COWORKER QUOTE', self.infer.prompts[0])
        self.assertEqual(select_for_reply(self.store.db, 'chat:x', 'y', 'hi', self.now, 0)[0]['origin'], 'coworker')

    def test_main_account_messages_that_are_bot_sends_or_mid_send_are_never_the_owners(self):
        self.graph.incoming = [message('q1', text='Kumusta ang PROJ-12?', when=1010)]
        self.worker.cycle()
        reply = self.store.db.execute("SELECT reply FROM messages WHERE source_id='q1'").fetchone()[0]
        self.graph.incoming.append(message('copy', 'me', 1150, reply))   # The bot's own text, not a sent id.
        self.now = 1100 + RECHECK_SECONDS + 1
        self.settle()
        self.assertEqual(self.infer.prompts, [])
        key = self.store.db.execute("SELECT key FROM messages WHERE source_id='q1'").fetchone()[0]
        self.assertIsNone(self.store.get(key)['lesson_pass'])
        self.graph.incoming.append(message('own-2', 'me', 1160, 'Answer him in Tagalog next time.'))
        self.store.progress_prepare(self.store.get(key), 'Checking now')
        self.store.progress_update(key, 'uncertain')
        self.now += RECHECK_SECONDS + 1
        self.settle()
        self.assertEqual(self.infer.prompts, [])   # A send in this chat is mid-flight: wait.

    def test_outcome_window_is_seven_days_in_sql_not_the_newest_fifty(self):
        self.graph.incoming = [message('q1', text='Kumusta ang PROJ-12?', when=1010)]
        self.worker.cycle()
        q1 = self.store.db.execute("SELECT * FROM messages WHERE source_id='q1'").fetchone()
        columns = q1.keys()
        with self.store.db:
            for number in range(60):   # Newer sent replies in another chat, all inside the seven-day window.
                values = dict(q1, key='filler-%02d' % number, conversation='chat:other-%02d' % number, source_id='f%02d' % number,
                              response_id='r%02d' % number, created='1970-01-01T00:25:%02d.000Z' % number)
                self.store.db.execute('INSERT INTO messages(' + ','.join(columns) + ') VALUES ('
                                      + ','.join('?' * len(columns)) + ')', [values[name] for name in columns])
        self.graph.incoming.append(message('q2', 'colleague', 1200, 'salamat, pero Tagalog please'))
        self.now = 1250
        self.worker.cycle()
        self.settle()
        self.assertEqual(len(self.infer.prompts), 1)
        self.assertIn('salamat', self.infer.prompts[0])

    def test_reply_sent_while_learning_is_off_is_never_judged_later(self):
        self.worker.behavior = {**self.worker.behavior, 'conversation_learning': False}
        self.graph.incoming = [message('q1', text='Kumusta ang PROJ-12?', when=1010)]
        self.worker.cycle()
        self.assertEqual(self.store.db.execute("SELECT lesson_pass FROM messages WHERE source_id='q1'").fetchone()[0], 'off')
        self.worker.behavior = {**self.worker.behavior, 'conversation_learning': True}
        self.graph.incoming.append(message('q2', 'colleague', 1200, 'salamat, pero Tagalog please'))
        self.now = 1250
        self.worker.cycle()
        self.settle()
        self.settle()
        self.assertEqual(self.infer.prompts, [])


if __name__ == '__main__':
    unittest.main()
