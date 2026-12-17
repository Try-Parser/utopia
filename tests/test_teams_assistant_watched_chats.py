"""Owner-chosen chat scope: watched group chats need no mention; chats ignored by topic prefix."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.behavior import reply_behavior
from teams_assistant.chat_policy import chat_policy
from teams_assistant.engine import Assistant
from teams_assistant.state import Store
from teams_assistant.webhooks import WebhookRuntime
from test_teams_assistant_engine import FakeKnowledge, TENANT, message
from test_teams_assistant_media import MediaAI, MediaGraph

WATCHED = '19:watched-chat@thread.v2'
MENTION = [{'mentioned': {'user': {'id': 'me'}}}]


class TopicGraph(MediaGraph):
    """One chat with a real Graph id and topic."""
    def __init__(self, chat_id=WATCHED, kind='group', topic='Release planning'):
        super().__init__()
        self.chat_id, self.kind, self.topic = chat_id, kind, topic

    def chats(self):
        return [self.get_chat(self.chat_id)]

    def get_chat(self, chat):
        return {'id': chat, 'chatType': self.kind, 'topic': self.topic}


class ChatPolicyVectors(unittest.TestCase):
    def test_policy_per_chat(self):
        behavior = reply_behavior({'reply_behavior': {'watched_group_chats': [WATCHED],
                                                      'ignored_chat_topic_prefixes': ['[Other team]']}})
        group = {'id': WATCHED, 'chatType': 'group', 'topic': 'Release planning'}
        self.assertEqual(chat_policy('group', group, behavior), {'setting': 'group_mentions', 'requires_mention': False})
        self.assertEqual(chat_policy('meeting', {**group, 'chatType': 'meeting'}, behavior)['requires_mention'], False)
        other = {**group, 'id': '19:other@thread.v2'}
        self.assertEqual(chat_policy('group', other, behavior), {'setting': 'group_mentions', 'requires_mention': True})
        self.assertIsNone(chat_policy('group', {**group, 'topic': '  [Other team] Daily sync'}, behavior))
        self.assertIsNotNone(chat_policy('group', {**other, 'topic': '[other team] Daily sync'}, behavior))   # Case-sensitive.
        self.assertIsNotNone(chat_policy('group', {**other, 'topic': 'Daily sync [Other team]'}, behavior))  # Prefix only.
        self.assertEqual(chat_policy('oneOnOne', {'id': '19:dm-chat@thread.v2', 'topic': None}, behavior),
                         {'setting': 'direct_messages', 'requires_mention': False})
        self.assertEqual(chat_policy('group'), {'setting': 'group_mentions', 'requires_mention': True})   # Old call form.

    def test_preferences_are_validated_and_deduplicated(self):
        value = reply_behavior({'reply_behavior': {'watched_group_chats': [WATCHED, WATCHED],
                                                   'ignored_chat_topic_prefixes': [' [Other team] ', '[Other team]']}})
        self.assertEqual(value['watched_group_chats'], [WATCHED])
        self.assertEqual(value['ignored_chat_topic_prefixes'], ['[Other team]'])
        for bad in ({'watched_group_chats': ['general']}, {'watched_group_chats': WATCHED},
                    {'watched_group_chats': ['19:a b@thread.v2']}, {'ignored_chat_topic_prefixes': ['']},
                    {'ignored_chat_topic_prefixes': [7]}, {'ignored_chat_topic_prefixes': ['x'] * 21}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                reply_behavior({'reply_behavior': bad})


class WatchedChatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = [1000]
        self.store = Store(Path(self.temp.name) / 'delivery.sqlite3', clock=lambda: self.now[0])
        self.addCleanup(self.store.close)
        self.ai = MediaAI()

    def worker(self, graph, **behavior):
        config = {'tenant_id': TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True,
                  'reply_behavior': {'acknowledgement': False, **behavior}}
        worker = Assistant(config, graph, FakeKnowledge(), self.ai, self.store, clock=lambda: self.now[0])
        worker.initialize()
        self.now[0] = 1100
        return worker

    def row(self, identity='m1'):
        value = self.store.db.execute('SELECT * FROM messages WHERE source_id=?', (identity,)).fetchone()
        return dict(value) if value else None

    def test_watched_group_chat_answers_without_a_mention(self):
        graph = TopicGraph()
        graph.incoming = [message(text='Is the release branch ready?')]
        worker = self.worker(graph, watched_group_chats=[WATCHED])
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        worker.process()
        self.assertEqual(self.row()['state'], 'sent')
        self.assertEqual(len(graph.sent), 1)

    def test_watched_group_chat_context_names_each_speaker(self):
        graph = TopicGraph()
        graph.context_rows = [message('c0', when=1005, text='The build failed earlier.')]
        graph.incoming = [message(text='Is the release branch ready?')]
        worker = self.worker(graph, watched_group_chats=[WATCHED])
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        worker.process()
        turns = [turn for inputs in self.ai.inputs for turn in inputs.get('context', ())]
        self.assertTrue(turns)
        self.assertTrue(all(turn.get('speaker') == 'Work participant' for turn in turns))

    def test_watched_group_chat_scan_takes_unmentioned_messages(self):
        graph = TopicGraph()
        graph.incoming = [message(text='Is the release branch ready?')]
        self.worker(graph, watched_group_chats=[WATCHED]).poll_chats()
        self.assertIsNotNone(self.row())

    def test_watched_group_chat_keeps_the_group_switch(self):
        graph = TopicGraph()
        graph.incoming = [message(text='Is the release branch ready?')]
        worker = self.worker(graph, watched_group_chats=[WATCHED], group_mentions=False)
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        self.assertIsNone(self.row())

    def test_unlisted_group_chat_still_needs_a_mention(self):
        graph = TopicGraph()
        graph.incoming = [message(text='Is the release branch ready?')]
        worker = self.worker(graph, watched_group_chats=['19:another-chat@thread.v2'])
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        worker.poll_chats()
        self.assertIsNone(self.row())
        self.assertEqual(self.ai.inputs, [])

    def test_ignored_topic_is_never_answered_even_with_a_mention(self):
        graph = TopicGraph(topic='[Other team] Daily sync')
        graph.incoming = [message(text='Can you check this?', mentions=MENTION)]
        worker = self.worker(graph, watched_group_chats=[WATCHED], ignored_chat_topic_prefixes=['[Other team]'])
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        worker.poll_chats()
        self.assertIsNone(self.row())
        runtime = WebhookRuntime(worker.config, graph, worker, self.temp.name, clock=lambda: self.now[0])
        self.assertFalse(any('watched-chat' in resource for resource in runtime._desired()))
        graph.topic = 'Release planning'
        self.assertTrue(any('watched-chat' in resource for resource in runtime._desired()))   # Control: listed once allowed.

    def test_retained_reply_in_a_newly_ignored_chat_is_dropped(self):
        graph = TopicGraph()
        graph.incoming = [message(text='Can you check this?', mentions=MENTION)]
        worker = self.worker(graph)
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        self.assertIsNotNone(self.row())
        graph.topic = '[Other team] Daily sync'
        worker.behavior['ignored_chat_topic_prefixes'] = ['[Other team]']
        worker.process()
        self.assertEqual(self.row()['state'], 'ignored')
        self.assertEqual(graph.sent, [])

    def test_prepared_reply_in_a_newly_ignored_chat_is_not_sent(self):
        graph = TopicGraph()
        graph.incoming = [message(text='Can you check this?', mentions=MENTION)]
        worker = self.worker(graph)
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        self.store.update(self.row()['key'], 'prepared', reply='A retained answer.', reply_route='general')
        graph.topic = '[Other team] Daily sync'
        worker.behavior['ignored_chat_topic_prefixes'] = ['[Other team]']
        worker.process()
        self.assertEqual(self.row()['state'], 'ignored')
        self.assertEqual(graph.sent, [])

    def route(self, worker, mentions=None):
        allowed = {'me', 'colleague', 'other'}
        return worker.intake.addressing(message(text='Did you rerun it?', mentions=mentions),
                                        {'kind': 'chat', 'chat_id': WATCHED}, False, allowed)['route']

    def test_watched_chat_message_addressed_to_someone_else_is_not_taken(self):
        other = [{'mentioned': {'user': {'id': 'other'}}}]
        worker = self.worker(TopicGraph(), watched_group_chats=[WATCHED])
        self.assertEqual(self.route(worker, other), 'denied')
        self.assertEqual(self.route(worker, other + MENTION), 'mention')
        self.assertEqual(self.route(worker), 'ordinary')
        everyone = [{'mentioned': {'conversation': {'id': WATCHED}}}, {'mentioned': {'tag': {'id': 't1'}}}]
        self.assertEqual(self.route(worker, everyone), 'ordinary')   # Everyone and tag mentions name no person.
        graph = TopicGraph()
        graph.incoming = [message(text='Did you rerun it?', mentions=other)]
        worker = self.worker(graph, watched_group_chats=[WATCHED])
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        self.assertIsNone(self.row())
        self.assertEqual(self.ai.inputs, [])

    def test_watched_chat_uses_the_group_switch_not_the_direct_switch(self):
        group_only = self.worker(TopicGraph(), watched_group_chats=[WATCHED], group_mentions=True, direct_messages=False)
        self.assertEqual(self.route(group_only), 'ordinary')
        direct_only = self.worker(TopicGraph(), watched_group_chats=[WATCHED], group_mentions=False, direct_messages=True)
        self.assertEqual(self.route(direct_only), 'denied')
        graph = TopicGraph()
        graph.incoming = [message(text='Is the release branch ready?')]
        worker = self.worker(graph, watched_group_chats=[WATCHED], group_mentions=True, direct_messages=False)
        worker.accept_event({'kind': 'chat', 'chat_id': WATCHED}, 'm1')
        self.assertIsNotNone(self.row())

    def test_direct_chat_is_unaffected(self):
        graph = TopicGraph(chat_id='19:direct-chat@thread.v2', kind='oneOnOne', topic=None)
        graph.incoming = [message(text='Is the release branch ready?')]
        worker = self.worker(graph, watched_group_chats=[WATCHED], ignored_chat_topic_prefixes=['[Other team]'])
        worker.accept_event({'kind': 'chat', 'chat_id': '19:direct-chat@thread.v2'}, 'm1')
        worker.process()
        self.assertEqual(self.row()['state'], 'sent')


if __name__ == '__main__':
    unittest.main()
