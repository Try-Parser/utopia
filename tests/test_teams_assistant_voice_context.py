"""Voice turns and replies to the assistant's own posts never lose their request context (read-only fix, 14 Dec)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from jarvis_harness import OWNER, JarvisCase, at
from teams_assistant import execution_state as execution
from teams_assistant import voice_intake
from teams_assistant.state import Store

REQUEST = '0b6f1d2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b'
CHAT = {'chat_id': 'chat-owner', 'alias': 'owner', 'name': 'Owner'}


class Worker:
    def __init__(self, store, now):
        self.store, self.clock = store, (lambda: now)


class VoiceContextTests(unittest.TestCase):
    def test_an_ingested_voice_turn_has_a_known_context_and_is_not_read_only(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(root / 'delivery.sqlite3')
        self.addCleanup(store.close)
        actions = root / 'actions'
        self.assertEqual(store.initialize_execution_state(actions)['availability'], 'complete')
        now = 1_800_000_000
        with store.db:
            store.db.execute("INSERT INTO metadata VALUES ('owner_chat',?)", (json.dumps(CHAT),))
            store.db.execute('INSERT INTO metadata VALUES (?,?)', (voice_intake.REQUEST_PREFIX + REQUEST,
                             json.dumps({'text': 'what is new', 'at': at(now)})))
        self.assertEqual(voice_intake.ingest_requests(Worker(store, now)), 1)
        key = store.db.execute("SELECT key FROM messages WHERE source_id=?", ('voice:' + REQUEST,)).fetchone()[0]
        known = store.db.execute('SELECT known, parent_key FROM request_contexts WHERE source_key=?', (key,)).fetchone()
        self.assertEqual(tuple(known), (1, None))
        context = execution.inspect_context(actions, key, 'owner')
        self.assertFalse(context['read_only'], context)


class EngineParentTests(JarvisCase):
    """An owner reply to the assistant's own briefing or owner-send post has no parent scope to wait for."""

    def addressed(self, source_key, posted_ago=30):
        self.graph.by_chat['chat'] = []
        self.graph.say('chat', 'bot-post', 'me', self.now - posted_ago, 'Morning briefing')
        reply = self.graph.say('chat', 'owner-reply', OWNER, self.now - 10, 'thanks, what about Sam?')
        reply['replyToId'] = 'bot-post'
        receipt = {'correlation': 'sent_final_reply', 'source_key': source_key}
        with patch.object(self.store, 'sent_response_record', return_value=receipt):
            return self.worker.intake.addressing(reply, {'kind': 'chat', 'chat_id': 'chat'}, False, {OWNER, 'me'})

    def test_a_reply_to_a_briefing_post_is_known_with_no_parent(self):
        # posted_ago=5: the post looks newer than the reply, so its parent proof fails (continuity 'unknown').
        for source, posted_ago in (('briefing:d:A', 30), ('owner-send:x', 30), ('briefing:d:B', 5)):
            with self.subTest(source=source):
                result = self.addressed(source, posted_ago)
                self.assertEqual((result['parent_key'], result['parent_known']), (None, True))

    def test_a_reply_to_an_ordinary_answer_keeps_its_parent(self):
        result = self.addressed('k-ordinary')
        self.assertEqual((result['parent_key'], result['parent_known']), ('k-ordinary', True))
        self.assertFalse(self.addressed('k-ordinary', posted_ago=5)['parent_known'])   # Unproven parent stays unknown.


if __name__ == '__main__':
    unittest.main()
