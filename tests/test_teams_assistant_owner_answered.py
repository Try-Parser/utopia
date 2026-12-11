"""A recovered message the owner already answered in Teams is never answered again in his name."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.delivery import ALREADY_ANSWERED
from teams_assistant.engine import Assistant
from teams_assistant.state import Store
from test_teams_assistant_engine import TENANT, FakeAI, FakeGraph, FakeKnowledge, message

ANSWER = 'I recommend keeping the ownership boundary explicit.'


class OwnerAnsweredTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000
        self.graph, self.ai = FakeGraph(), FakeAI()
        self.store = Store(Path(temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        config = {'tenant_id': TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True,
                  'reply_behavior': {'acknowledgement': False}}
        self.worker = Assistant(config, self.graph, FakeKnowledge(), self.ai, self.store, clock=lambda: self.now)
        self.worker.initialize()
        self.now = 1100
        self.graph.incoming = [message('q1', when=1010)]
        self.worker.poll_chats()   # Recovered and queued; not answered yet.
        self.row = self.store.pending()[0]

    def state(self):
        saved = self.store.get(self.row['key'])
        return saved['state'], saved['last_error']

    def test_a_recovered_row_with_a_later_owner_message_is_skipped_before_any_answer(self):
        self.graph.incoming.append(message('owner-elsewhere', 'me', 1050, 'Done, I merged it this morning.'))
        self.worker.process()
        self.assertEqual(self.state(), ('ignored', ALREADY_ANSWERED))
        self.assertEqual((self.ai.classifications, self.ai.calls, self.graph.sent), (0, 0, []))   # Never answered.

    def test_the_assistants_own_acknowledgement_for_the_row_never_counts(self):
        self.graph.incoming.append(message('ack-1', 'me', 1040, 'Checking the ticket now.'))
        self.store.progress_prepare(self.row, 'Checking the ticket now.')
        self.store.progress_update(self.row['key'], 'sent', response_id='ack-1')
        self.worker.process()
        self.assertEqual(self.state()[0], 'sent')
        self.assertEqual(self.graph.sent[-1][1].splitlines()[0], ANSWER)

    def test_the_assistants_own_earlier_reply_never_counts(self):
        self.graph.incoming.append(message('q0', when=1005, text='Earlier question'))
        self.worker.poll_chats()
        self.worker.process()   # The older question is answered first; its reply is the assistant's own self message.
        self.assertEqual(self.state()[0], 'queued')
        self.worker.process()
        self.assertEqual(self.state()[0], 'sent')
        self.assertEqual(self.store.counts(), {'sent': 2})

    def test_a_row_with_no_later_self_message_is_answered(self):
        self.graph.incoming.append(message('owner-before', 'me', 1001, 'Morning all.'))   # Before the row: no answer.
        self.worker.process()
        self.assertEqual(self.state()[0], 'sent')
        self.assertEqual(self.graph.sent[0][1].splitlines()[0], ANSWER)

    def test_a_prepared_row_is_checked_again_just_before_its_send(self):
        self.store.update(self.row['key'], 'prepared', reply=ANSWER, reply_route='project')
        self.graph.incoming.append(message('owner-later', 'me', 1090, 'Answered this already.'))
        self.worker.process()
        self.assertEqual(self.state(), ('ignored', ALREADY_ANSWERED))
        self.assertEqual(self.graph.sent, [])

    def test_rows_in_sending_or_uncertain_are_never_touched(self):
        self.graph.incoming.append(message('owner-later', 'me', 1090, 'Answered this already.'))
        for state in ('sending', 'uncertain'):
            with self.subTest(state=state):
                self.store.update(self.row['key'], state, reply=ANSWER, sending_at=1080, next_attempt=0)
                self.worker.process()
                self.assertNotEqual(self.state()[1], ALREADY_ANSWERED)
                self.assertIn(self.state()[0], ('sending', 'uncertain'))


if __name__ == '__main__':
    unittest.main()
