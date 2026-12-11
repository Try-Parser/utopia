"""Two answer lanes (ADR 0042 amendment): a quick reply is never stuck behind a long task run."""
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import grounding, worker_watchdog
from teams_assistant.answer_result import AnswerResult
from teams_assistant.engine import Assistant
from teams_assistant.provider import LocalAI
from teams_assistant.state import Store
from test_teams_assistant_engine import TENANT, FakeGraph, FakeKnowledge, message, timestamp
from test_teams_assistant_grounding import CLAIM, GroundingAI
from test_teams_assistant_provider import Registry

TASK = 'Run the e2e suite on stage1 and report'
EDITED = 'Run the e2e suite on stage2 and report'
GREETING = 'Good morning!'
QUICK_REPLY = 'Morning! Quick answer while the task runs.'
SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


class ChatsGraph(FakeGraph):
    """Two one-to-one chats; every reply is recorded as (chat, text) in send order."""
    def __init__(self):
        super().__init__()
        self.by_chat = {'a': [], 'b': []}
        self.on_send = None

    def chats(self):
        return [{'id': chat, 'chatType': 'oneOnOne'} for chat in self.by_chat]

    def messages(self, chat, since=None):
        return [m for m in self.by_chat.get(chat, []) if since is None or timestamp(m['createdDateTime']) > timestamp(since)]

    def send_chat(self, chat, reply):
        result = super().send_chat(chat, reply)
        if self.on_send is not None:
            self.on_send(chat, reply)
        return result


class LaneAI(GroundingAI):
    """The task run blocks until released; a message the classifier marks needs_execution=False is quick-eligible."""
    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.quick = {GREETING}
        self.running = self.most_running = 0
        self.guard = threading.Lock()
        self.tool_free, self.quick_reply = [], {'decision': 'general', 'reply': QUICK_REPLY, 'source_ids': []}
        self.investigated = []

    def classify(self, q, history=(), **inputs):
        verdict = super().classify(q, history)
        return {**verdict, 'needs_execution': q not in self.quick}

    def investigate(self, q, knowledge, history=(), **inputs):
        with self.guard:
            self.running += 1
            self.most_running = max(self.most_running, self.running)
            self.investigated.append(q)
        try:
            if q == TASK and not self.release.wait(10):
                raise RuntimeError('Fixture task was never released')
            return super().investigate(q, knowledge, history, **inputs)
        finally:
            with self.guard:
                self.running -= 1

    def answer_without_tools(self, q, history=(), **inputs):
        self.tool_free.append(q)
        return AnswerResult((dict(self.quick_reply), []), provider='claude')


class FastLaneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000
        self.graph, self.ai = ChatsGraph(), LaneAI()
        self.addCleanup(self.ai.release.set)   # Never leave a fixture lane thread waiting.
        self.store = Store(Path(temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        config = {'tenant_id': TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True,
                  'reply_behavior': {'acknowledgement': False}}
        self.worker = Assistant(config, self.graph, FakeKnowledge(), self.ai, self.store, clock=lambda: self.now)
        self.worker.initialize()
        self.lanes = []
        self.worker.on_lane = lambda lane, key: self.lanes.append((lane, key))
        self.now = 1100

    def arrive(self, chat, identity, text, when):
        self.graph.by_chat[chat].append(message(identity, when=when, text=text))

    def key(self, identity):
        return self.store.db.execute('SELECT key FROM messages WHERE source_id=?', (identity,)).fetchone()[0]

    def replies(self):
        return [text.splitlines()[0] for _, text in self.graph.sent]

    def settle(self):
        """The live worker's non-waiting pass, repeated until no quick answer is in flight."""
        deadline = time.monotonic() + 5
        while True:
            self.worker.process(wait=False)
            if 'Q' not in self.worker.lanes.jobs or time.monotonic() > deadline:
                return
            time.sleep(0.01)

    def test_a_greeting_is_answered_while_a_native_run_is_busy(self):
        self.arrive('a', 'task', TASK, 1010)
        self.arrive('b', 'hello', GREETING, 1020)
        self.graph.on_send = lambda chat, reply: self.ai.release.set() if chat == 'b' else None
        self.worker.cycle()
        self.assertEqual(self.replies(), [QUICK_REPLY, 'I recommend keeping the ownership boundary explicit.'])
        self.assertEqual(self.ai.tool_free, [GREETING])   # Tool-free in lane Q, never a second native run.
        self.assertEqual(self.ai.most_running, 1)
        self.assertEqual(self.store.counts(), {'sent': 2})
        task, hello = self.key('task'), self.key('hello')
        self.assertEqual(self.lanes, [('N', task), ('Q', hello), ('Q', None), ('N', None)])   # Per-lane marks.

    def test_a_second_message_in_the_same_chat_waits_for_the_reply_in_flight(self):
        self.arrive('a', 'task', TASK, 1010)
        self.arrive('a', 'thanks', GREETING, 1020)
        self.worker.poll_chats()
        self.settle()
        self.assertEqual((self.graph.sent, self.ai.tool_free), ([], []))   # Nothing overtook the running task.
        self.assertEqual(self.store.get(self.key('thanks'))['state'], 'queued')
        self.ai.release.set()
        self.worker.process()
        self.worker.process()
        self.assertEqual([source for _, source, _ in self.graph.quoted], ['task', 'thanks'])   # In arrival order.
        self.assertEqual(self.ai.tool_free, [])   # Lane N was idle by then: the normal native path.
        self.assertEqual(self.store.counts(), {'sent': 2})

    def test_a_message_needing_the_busy_lane_waits_in_memory_without_a_requeue_loop(self):
        copies = []
        self.ai.lane_copy = lambda: copies.append(self.ai) or self.ai
        self.arrive('a', 'task', TASK, 1010)
        self.arrive('b', 'second', 'Deploy the hotfix to stage1', 1020)
        self.worker.poll_chats()
        self.settle()
        waiting = self.key('second')
        self.assertEqual(self.store.get(waiting)['state'], 'generating')
        self.assertIn(waiting, self.worker.lanes.waiting)
        self.assertEqual(len(copies), 2)   # The waiting row holds the copy taken when its provider was pinned.
        self.assertIs(self.worker.lanes.waiting[waiting].ai, self.ai)
        classified = self.ai.classifications
        self.settle()
        self.assertEqual(self.ai.classifications, classified)   # Its verdict is kept, not classified again.
        self.ai.release.set()
        self.worker.process()
        self.assertEqual(self.store.counts(), {'sent': 2})
        self.assertEqual(self.ai.most_running, 1)
        self.assertEqual(len(copies), 2)   # Dispatching it later takes no new copy.

    def test_an_edit_then_a_reconnect_answers_the_edited_question_once_the_run_ends(self):
        self.arrive('a', 'task', TASK, 1010)
        self.worker.poll_chats()
        self.settle()
        task = self.key('task')
        self.store.update(task, 'queued', question=EDITED)   # What an edit does to an unanswered row.
        self.worker.initialize()   # A reconnect: bind re-queues 'generating' rows, then the lanes reclaim theirs.
        self.assertEqual(self.store.get(task)['state'], 'queued')
        self.ai.release.set()
        self.worker.process()
        self.worker.process()
        self.assertEqual(self.ai.investigated, [TASK, EDITED])
        self.assertEqual(self.store.get(task)['state'], 'sent')
        self.assertEqual(len(self.graph.sent), 1)   # The stale answer to the old question is never sent.

    def test_a_tool_free_answer_with_a_project_claim_gets_the_one_grounding_repair(self):
        self.ai.quick_reply = {'decision': 'answer', 'reply': CLAIM + '.', 'source_ids': []}
        self.ai.verdict = {'safe': True, 'grounded': False, 'unsupported': [CLAIM]}
        self.arrive('a', 'task', TASK, 1010)
        self.arrive('b', 'status', GREETING, 1020)
        self.graph.on_send = lambda chat, reply: self.ai.release.set() if chat == 'b' else None
        self.worker.cycle()
        quick = next(review for review in self.ai.reviews if review['reply'] == CLAIM + '.')
        self.assertEqual(quick['evidence'], [grounding.TOOL_FREE])   # Judged with nothing read.
        self.assertEqual((self.graph.sent[0][0], self.replies()[0]), ('b', 'Repaired: the deployment could not be confirmed.'))
        self.assertEqual(self.store.get(self.key('status'))['state'], 'sent')   # Repaired, never held.

    def test_answers_return_result_objects_and_no_run_state_stays_on_the_provider(self):
        names = re.compile(r'\b(?:self|ai)\.last_(?:answer_native|observed|native_note|proposal_failure)\b')
        found = [str(path.name) for path in (SCRIPTS / 'teams_assistant').glob('*.py') if names.search(path.read_text('utf-8'))]
        self.assertEqual(found, [])
        ai = LocalAI({'provider': 'auto'}, registry=Registry(('codex', 'claude')))
        lane = ai.lane_copy()
        self.assertIs(lane.shared, ai.shared)   # Cooldown, credit and the Codex check are shared and locked.
        lane.selected_provider = 'claude'
        self.assertIsNone(ai.selected_provider)   # Each lane's own selection.
        lane.shared.cool('codex', lane.clock() + 60)
        self.assertIn('codex', ai._cooling())
        result = AnswerResult(({'reply': 'x'}, []), provider='claude', native=True, observed=[{'tool': 'Read'}])
        self.assertEqual(self.worker._produced_by('codex', result), 'claude')
        self.assertEqual(self.worker._produced_by('codex', ({'reply': 'x'}, [])), 'codex')   # A plain double.
        answer, sources = result
        self.assertEqual((answer, sources, result.native, result.observed), ({'reply': 'x'}, [], True, ({'tool': 'Read'},)))


class LaneWatchdogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'state.sqlite')
        self.addCleanup(self.store.close)

    def test_both_lane_marks_count_once_per_message(self):
        worker_watchdog.mark(self.store, 'loop-row')
        worker_watchdog.mark(self.store, 'native-row', 'N')
        worker_watchdog.mark(self.store, 'loop-row', 'Q')   # The same message under two marks counts once.
        self.assertEqual(worker_watchdog.recover_interrupted(self.store), 1)
        for key in ('loop-row', 'native-row'):
            self.assertEqual(self.store.get_meta(worker_watchdog.INTERRUPTED + key), '1')
        self.assertEqual([self.store.get_meta(mark) for mark in worker_watchdog.MARKS], [None, None, None])
        worker_watchdog.mark(self.store, 'native-row', 'N')
        worker_watchdog.finished(self.store, 'N')
        self.assertIsNone(worker_watchdog.recover_interrupted(self.store))

    def test_a_lane_counts_awake_time_only_while_busy_with_its_own_limit(self):
        now, busy = [0.0], [False]
        dog = worker_watchdog.LoopWatchdog(60, clock=lambda: now[0], idle=lambda: not busy[0])
        for _ in range(10):
            now[0] += 30
            self.assertFalse(dog.tick())   # An idle lane never stalls, however long the loop runs.
        busy[0] = True
        results = []
        for _ in range(4):
            now[0] += 30
            results.append(dog.tick())
        self.assertEqual(results, [False, False, True, True])
        self.assertLess(worker_watchdog.quick_limit({}), worker_watchdog.stall_limit({}))

    def test_back_to_back_jobs_on_a_lane_never_add_up(self):
        now, busy = [0.0], [False]
        dog = worker_watchdog.LoopWatchdog(100, clock=lambda: now[0], idle=lambda: not busy[0])
        on_lane = worker_watchdog.lane_hook(self.store, {'N': dog})
        self.assertFalse(dog.tick())
        for job in ('first', 'second'):   # Two 60 s jobs; no 30 s wake ever sees the lane idle between them.
            on_lane('N', job)
            busy[0] = True
            for _ in range(2):
                now[0] += 30
                self.assertFalse(dog.tick(), job)
            on_lane('N', None)
        self.assertIsNone(self.store.get_meta(worker_watchdog.LANE_MARKS['N']))


if __name__ == '__main__':
    unittest.main()
