"""Messages older than the answer-age bound are never answered automatically, no network."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.answer_age import MAX_ANSWER_AGE_HOURS,TOO_OLD,too_old
import test_teams_assistant_engine as engine_tests
from test_teams_assistant_engine import message

HOUR=3600
CREATED=1010   # message() default source time


class AnswerAgeTests(unittest.TestCase):
    setUp=engine_tests.AssistantTests.setUp

    def row(self):return dict(self.store.db.execute('SELECT * FROM messages').fetchone())

    def polled(self):
        self.graph.incoming=[message()]
        self.worker.poll_chats()
        return self.row()

    def assert_too_old(self):
        row=self.row()
        self.assertEqual((row['state'],row['last_error']),('ignored',TOO_OLD))
        self.assertEqual(self.graph.sent,[])

    def test_bound_is_one_constant_of_24_hours(self):
        self.assertEqual(MAX_ANSWER_AGE_HOURS,24)
        self.assertEqual(TOO_OLD,'Too old to answer automatically (over 24 hours)')

    def test_queued_message_25_hours_old_is_ignored_without_any_generation(self):
        self.polled()
        self.now=CREATED+25*HOUR
        self.worker.process()
        self.assert_too_old()
        self.assertEqual((self.ai.calls,self.ai.classifications),(0,0))
        self.assertEqual(self.store.counts(),{'ignored':1})

    def test_queued_message_23_hours_old_is_answered(self):
        self.polled()
        self.now=CREATED+23*HOUR
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(len(self.graph.sent),1)

    def test_age_crossing_the_bound_during_generation_is_ignored_before_sending(self):
        self.polled()
        self.now=CREATED+24*HOUR-10
        original=self.ai.answer
        def slow(*args,**kwargs):
            self.now+=60
            return original(*args,**kwargs)
        self.ai.answer=slow
        self.worker.process()
        self.assertEqual(self.ai.calls,1)
        self.assert_too_old()

    def test_retained_prepared_reply_is_ignored_before_send_when_old(self):
        row=self.polled()
        self.store.update(row['key'],'prepared',reply='A retained answer.',reply_route='project')
        self.now=CREATED+25*HOUR
        self.worker.process()
        self.assert_too_old()
        self.assertEqual(self.ai.calls,0)

    def test_retained_prepared_reply_within_the_bound_is_still_sent(self):
        row=self.polled()
        self.store.update(row['key'],'prepared',reply='A retained answer.',reply_route='project')
        self.now=CREATED+HOUR
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')

    def test_held_sends_are_never_ignored_for_age(self):
        row=self.polled()
        self.store.update(row['key'],'sending',reply='Maybe delivered.',sending_at=1200)
        self.now=CREATED+40*HOUR
        self.worker.process()
        self.assertEqual(self.row()['state'],'sending')
        self.store.update(row['key'],'uncertain',next_attempt=0)
        self.worker.process()
        self.assertNotEqual(self.row()['last_error'],TOO_OLD)
        self.assertNotEqual(self.row()['state'],'ignored')

    def test_prepared_reply_with_an_earlier_send_attempt_goes_to_reconciliation_not_ignored(self):
        row=self.polled()
        self.store.update(row['key'],'prepared',reply='Maybe delivered.',reply_route='project',sending_at=1200)
        self.now=CREATED+40*HOUR
        self.worker.process()
        self.assertEqual(self.row()['state'],'uncertain')
        self.assertEqual(self.graph.sent,[])

    def test_final_held_behind_an_unknown_acknowledgement_stays_held(self):
        row=self.polled()
        self.store.update(row['key'],'prepared',reply='Final answer.',reply_route='project')
        self.store.progress_prepare(row,'Checking now.')
        self.store.progress_update(row['key'],'uncertain',sending_at=1200)
        self.now=CREATED+40*HOUR
        self.worker.process()
        self.assertEqual(self.row()['state'],'prepared')
        self.assertNotEqual(self.row()['last_error'],TOO_OLD)
        self.assertEqual(self.graph.sent,[])

    def test_unparsable_created_time_is_treated_as_too_old(self):
        row=self.polled()
        self.store.db.execute('UPDATE messages SET created=? WHERE key=?',('not-a-time',row['key']))
        self.store.db.commit()
        self.worker.process()
        self.assert_too_old()
        self.assertEqual(self.ai.calls,0)

    def test_source_time_slightly_ahead_of_the_worker_clock_is_answered(self):
        self.graph.incoming=[message(when=1300)]
        self.worker.poll_chats()
        self.assertEqual(self.row()['state'],'queued')
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')

    def test_worker_clock_far_ahead_makes_the_message_too_old(self):
        self.polled()
        self.now=CREATED+30*24*HOUR
        self.worker.process()
        self.assert_too_old()

    def test_too_old_boundaries(self):
        created='1970-01-01T00:16:50.000Z'   # epoch 1010
        self.assertFalse(too_old(created,CREATED+24*HOUR))
        self.assertTrue(too_old(created,CREATED+24*HOUR+1))
        self.assertFalse(too_old(created,CREATED-600))
        for bad in (None,'','2026-12-10T00:00:00',42,'x'*50):
            self.assertTrue(too_old(bad,CREATED))


if __name__=='__main__':
    unittest.main()
