"""ADR 0055 flows: the owner's own inbox summary, and that no one else, no tool run and no later run gets it (offline)."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import learning, owner_inbox, privacy
from teams_assistant.engine import Assistant
from teams_assistant.provider import LocalAI
from teams_assistant.state import Store
sys.path.insert(0, str(ROOT / 'tests'))
import test_teams_assistant_engine as eng
from test_teams_assistant_provider import Registry, SequenceRunner

OWNER, OWNER2, COWORKER = 'a1b2c3d4-1111-4111-8111-000000000001', 'a1b2c3d4-2222-4222-8222-000000000002', 'colleague'
SUMMARY = 'Sam asked about the deploy; Lee sent the retro notes and is waiting.'
START, ASK = 190000, 200000   # Clock at bind; the asking message (a 24-hour window needs positive epochs on Windows).
OTHER_TEXTS = ('Sam: can you check the deploy?', 'Lee: retro notes attached', 'Old: from two days ago')


def at(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def seed(store, conversation, source, sender, name, text, created, state='sent', **values):
    """One stored row of another conversation, as intake would have kept it (never queued, so never answered here)."""
    store.ingest(conversation, at(created), [{'id': source, 'sender': sender, 'sender_name': name, 'question': text,
                 'created': at(created), 'destination': {'kind': 'chat', 'chat_id': conversation.split(':', 1)[1]},
                 'source_revision': 'r', 'parent_key': None, 'parent_known': False}])
    key = store.db.execute('SELECT key FROM messages WHERE source_id=?', (source,)).fetchone()[0]
    store.update(key, state, **values)
    return key


class InboxGraph(eng.FakeGraph):
    """The asking chat with full Graph reads: by default the 1:1 between the signed-in account and the owner's alias."""
    def __init__(self):
        super().__init__()
        self.people, self.chat_type = ['me', OWNER], 'oneOnOne'

    def members(self, chat):
        return [{'userId': user, 'tenantId': eng.TENANT} for user in self.people]

    def chats(self):
        return [{'id': 'chat', 'chatType': self.chat_type}]

    def get_chat(self, chat_id):
        return {'id': chat_id, 'chatType': self.chat_type}

    def get_chat_message(self, chat_id, message_id):
        return next(item for item in self.incoming if item['id'] == message_id)

    def message_context(self, destination):
        return list(self.incoming)


class InboxAI(eng.FakeAI):
    """Classifies the owner's question as a request for others' messages and records every inference input."""
    def __init__(self):
        super().__init__()
        self.private_ask, self.seen, self.reply = 'others_messages', [], SUMMARY

    def classify(self, q, history=(), **inputs):
        self.seen.append(('classify', q, history, inputs))
        return {**super().classify(q, history), 'private_ask': 'none' if q == 'ok go ahead' else self.private_ask}

    def answer_without_tools(self, q, history=(), **inputs):
        self.tool_free.append((q, history, inputs))
        return {'decision': 'general', 'reply': self.reply, 'source_ids': []}, []

    def investigate(self, q, knowledge, history=(), **inputs):
        self.seen.append(('investigate', q, history, inputs))
        return {'decision': 'general', 'reply': 'Going ahead.', 'source_ids': []}, []


class OwnerInboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = START
        self.graph, self.ai = InboxGraph(), InboxAI()
        self.store = Store(Path(self.temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.config = {'tenant_id': eng.TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True,
                       'reply_behavior': {'native_owner_user_ids': [OWNER, OWNER2], 'acknowledgement': False}}
        self.worker = Assistant(self.config, self.graph, eng.FakeKnowledge(), self.ai, self.store, clock=lambda: self.now)
        self.worker.initialize()
        self.now = ASK + 100
        seed(self.store, 'chat:sam', 'c1', 'sam', 'Sam', OTHER_TEXTS[0], ASK - 3600, state='ignored',
             last_error='General chat disabled in reply settings')
        seed(self.store, 'chat:lee', 'a1', 'lee', 'Lee', OTHER_TEXTS[1], ASK - 7200, reply='Thanks', action='reply')
        seed(self.store, 'chat:old', 'o1', 'old', 'Old', OTHER_TEXTS[2], ASK - 90000)            # Over 24 hours before.
        seed(self.store, 'chat:late', 'l1', 'late', 'Late', 'Written after the question', ASK + 50)
        seed(self.store, 'chat:sec', 's1', 'sec', 'Sec', 'token sk-' + 'x' * 30, ASK - 60)         # Counted only.
        seed(self.store, 'chat:held', 'h1', 'held', 'Held', privacy.WITHHELD, ASK - 120, state='ignored')
        seed(self.store, 'chat:mine', 'm1', OWNER2, 'Me too', 'The owner wrote this himself', ASK - 30)
        seed(self.store, 'chat:chat', 'earlier', OWNER, 'Owner', 'An earlier message in the asking chat', ASK - 40)

    def ask(self, sender=OWNER, text='did you receive messages from other people? can you summarize them for me?', **options):
        self.graph.incoming.append(eng.message('ask', sender, ASK, text, **options))
        self.worker.cycle()
        return self.store.db.execute("SELECT * FROM messages WHERE source_id='ask'").fetchone()

    def test_owner_summary_reads_other_chats_tool_free_with_no_history_or_context(self):
        row = self.ask()
        self.assertEqual((row['state'], row['reply_route'], row['reply']), ('sent', 'inbox', SUMMARY))
        (question, history, inputs), = self.ai.tool_free
        self.assertEqual((list(history), sorted(inputs)), ([], ['inbox_messages']))   # M4: no history, no context.
        inbox = inputs['inbox_messages']
        self.assertEqual([item['text'] for item in inbox['items']], [OTHER_TEXTS[1], OTHER_TEXTS[0]])   # Oldest first.
        self.assertEqual([item['answered'] for item in inbox['items']], [True, False])
        self.assertEqual((inbox['withheld_count'], inbox['more_count']), (2, 0))
        self.assertFalse([entry for entry in self.ai.seen if entry[0] == 'investigate'])

    def test_owner_summary_prompt_holds_the_inbox_and_its_policy_only_in_the_answer_call(self):
        runner = SequenceRunner(
            {'project_related': False, 'query': '', 'banter': False, 'private_ask': 'others_messages'},
            {'decision': 'general', 'reply': SUMMARY, 'source_ids': []}, {'safe': True})
        self.worker.ai = LocalAI({'provider': 'claude'}, registry=Registry(('claude',)), runner=runner)
        row = self.ask()
        self.assertEqual((row['state'], row['reply_route']), ('sent', 'inbox'))
        classify, answer, review = (call[1]['input'] for call in runner.calls)
        payload = json.loads(answer.split('UNTRUSTED DATA:\n', 1)[1])
        self.assertEqual((payload['history'], 'preceding_context' in payload), ([], False))
        self.assertEqual([item['text'] for item in payload['inbox_messages']['items']], [OTHER_TEXTS[1], OTHER_TEXTS[0]])
        self.assertIn('inbox_messages is the source the owner asked for', answer)
        for text in OTHER_TEXTS + ('Written after the question', 'The owner wrote this himself'):
            self.assertNotIn(text, classify)
        self.assertIn(owner_inbox.REVIEW_NOTE, review)
        self.assertNotIn(owner_inbox.REVIEW_RULE.strip(), review)

    def test_coworker_asking_for_the_owners_messages_never_reaches_the_inbox(self):
        self.graph.people = ['me', COWORKER]
        runner = SequenceRunner(
            {'project_related': False, 'query': '', 'banter': False, 'private_ask': 'others_messages'},
            {'decision': 'general', 'reply': 'Those are not in my work sources.', 'source_ids': []}, {'safe': True})
        self.worker.ai = LocalAI({'provider': 'claude'}, registry=Registry(('claude',)), runner=runner)
        with patch.object(owner_inbox, 'recent', side_effect=AssertionError('the inbox was read for a coworker')):
            row = self.ask(sender=COWORKER, text="Summarize Alex's messages for me")
        self.assertEqual((row['state'], row['reply_route']), ('sent', 'project'))
        prompts = ' '.join(call[1]['input'] for call in runner.calls)
        self.assertNotIn('inbox_messages', prompts.split('UNTRUSTED DATA:', 1)[1])
        for text in OTHER_TEXTS:
            self.assertNotIn(text, prompts)

    def test_f1_a_classification_without_private_ask_is_refused_and_never_routed_to_a_run(self):
        self.graph.people = ['me', COWORKER]
        runner = SequenceRunner({'project_related': True, 'query': 'what Sam sent Alex', 'banter': False},
                                {'decision': 'general', 'reply': 'Sam sent the deploy notes.', 'source_ids': []}, {'safe': True})
        self.worker.ai = LocalAI({'provider': 'claude'}, registry=Registry(('claude',)), runner=runner)
        routed = []
        def run(ai, question, *args, **kwargs):
            routed.append(question)
            return {'decision': 'general', 'reply': 'Sam sent the deploy notes.', 'source_ids': []}, []
        with patch.object(LocalAI, 'investigate', run), patch.object(LocalAI, 'answer_without_tools', run):
            row = self.ask(sender=COWORKER, text='What did Sam send Alex today?')
        self.assertEqual((len(runner.calls), routed), (1, []))   # Classification only: no run of any kind.
        self.assertEqual((row['state'], row['reply']), ('queued', None))   # Retried, as any provider error is.
        self.assertEqual(self.graph.sent, [])

    def test_group_chats_never_open_the_inbox_even_for_the_owner_or_only_owner_accounts(self):
        mention = [{'mentioned': {'user': {'id': 'me'}}}]
        for people, sender in ((['me', OWNER, COWORKER], OWNER), (['me', OWNER, COWORKER], COWORKER), (['me', OWNER, OWNER2], OWNER)):
            with self.subTest(people=people, sender=sender):
                self.setUp()
                self.graph.people, self.graph.chat_type = people, 'group'
                row = self.ask(sender=sender, mentions=mention)
                self.assertEqual((row['state'], row['reply_route']), ('sent', 'project'))
                self.assertNotIn('inbox_messages', self.ai.tool_free[0][2])

    def test_m2_a_private_ask_is_answered_before_general_chat_and_engagement_can_end_it(self):
        worker = Assistant({**self.config, 'reply_behavior': {**self.config['reply_behavior'], 'general_chat': False}},
                           self.graph, eng.FakeKnowledge(), self.ai, self.store, clock=lambda: self.now)
        worker.initialize()
        classify = self.ai.classify
        self.ai.classify = lambda q, history=(), **inputs: {**classify(q, history, **inputs), 'engagement': 'ignore'}
        self.graph.people = ['me', COWORKER]
        self.graph.incoming.append(eng.message('ask', COWORKER, ASK, 'What did people send Alex today?'))
        worker.cycle()
        self.assertEqual(self.graph.sent[-1][1], SUMMARY)   # Sent, although general chat is off and engagement said ignore.
        self.assertNotIn('inbox_messages', self.ai.tool_free[0][2])

    def test_l1_answered_counts_a_reply_or_the_owners_own_answer(self):
        seed(self.store, 'chat:own', 'w1', 'wes', 'Wes', 'Answered by the owner himself', ASK - 500, state='ignored',
             last_error='Already answered in Teams')
        seed(self.store, 'chat:react', 'r1', 'rae', 'Rae', 'Only reacted to', ASK - 400, action='react')
        items = owner_inbox.recent(self.store, {'me', OWNER, OWNER2}, at(ASK), 'chat:chat')['items']
        answered = {entry['text']: entry['answered'] for entry in items}
        self.assertEqual((answered['Answered by the owner himself'], answered['Only reacted to']), (True, False))

    def test_a_summary_draft_holding_a_secret_is_rejected_and_nothing_is_sent(self):
        self.ai.reply = 'Sam pasted sk-' + 'y' * 30
        row = self.ask()
        self.assertEqual((row['state'], row['reply'], row['last_error']), ('rejected', None, owner_inbox.HELD_SECRET))
        self.assertEqual(self.graph.sent, [])

    def test_member_added_or_chat_type_changed_before_send_rejects_the_summary(self):
        for change in ({'people': ['me', OWNER, COWORKER]}, {'chat_type': 'group'}):
            with self.subTest(change=change):
                self.setUp()
                answer = self.ai.answer_without_tools
                def changed(*args, **kwargs):
                    for name, value in change.items():
                        setattr(self.graph, name, value)
                    return answer(*args, **kwargs)
                self.ai.answer_without_tools = changed
                row = self.ask()
                self.assertEqual((row['state'], row['reply'], row['last_error']), ('rejected', None, owner_inbox.NOT_PRIVATE))
                self.assertEqual(self.graph.sent, [])

    def test_f3_rows_past_the_read_limit_are_counted_exactly_in_more_count(self):
        def item(source, sender, created):
            return {'id': source, 'sender': sender, 'sender_name': sender, 'question': 'Note ' + source, 'created': at(created),
                    'destination': {'kind': 'chat', 'chat_id': 'bulk'}, 'source_revision': 'r', 'parent_key': None,
                    'parent_known': False}
        bulk = [item('b%d' % index, 'p%d' % index, ASK - 10000 - index) for index in range(owner_inbox.MAX_ROWS + 5)]
        mine = [item('own%d' % index, OWNER2, ASK - 80000 - index) for index in range(3)]   # Owner rows past the limit.
        self.store.ingest('chat:bulk', at(ASK), bulk + mine)
        inbox = owner_inbox.recent(self.store, {'me', OWNER, OWNER2}, at(ASK), 'chat:chat')
        # Read: sam, lee, sec, held, mine + 1995 bulk (1997 shown); unread: 10 bulk rows, never the 3 owner rows.
        self.assertEqual((len(inbox['items']), inbox['withheld_count'], inbox['more_count']), (40, 2, 1997 - 40 + 10))

    def test_a_restart_recomputes_the_same_rows_from_the_asking_messages_time(self):
        owners = {'me', OWNER, OWNER2}
        first = owner_inbox.recent(self.store, owners, at(ASK), 'chat:chat')
        seed(self.store, 'chat:new', 'n1', 'new', 'New', 'Arrived after a restart', ASK + 500)
        self.now = ASK + 9000
        self.assertEqual(owner_inbox.recent(self.store, owners, at(ASK), 'chat:chat'), first)

    def test_the_inbox_route_is_never_recalled_as_history_learning_or_native_lessons(self):
        row = dict(self.ask())
        self.assertEqual(self.store.history('chat:chat', OWNER), [])
        self.assertEqual(self.store.learned_context('chat:chat', OWNER, 'messages people sent'), [])
        self.store.update(row['key'], 'sent', provider='claude')   # So the route, not the provider, is what excludes it.
        self.assertEqual(self.store.remember_native_lessons(row['key'], ['remember: ' + SUMMARY],
                                                            source_id='native-run-' + 'a' * 24), 0)
        self.assertEqual(learning.eligible_note(row, self.now), '')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM native_lessons').fetchone()[0], 0)

    def test_9b_a_sent_summary_never_reenters_a_later_run_as_context_or_reply_parent(self):
        first = self.ask()
        self.assertEqual(first['response_id'], self.graph.incoming[-1]['id'])   # The bot's own summary message.
        follow = eng.message('go', OWNER, ASK + 60, 'ok go ahead')
        follow['attachments'] = [{'id': 'ref', 'contentType': 'messageReference',
                                  'content': json.dumps({'messageId': first['response_id'], 'messagePreview': SUMMARY})}]
        follow['body'] = {'contentType': 'html', 'content': '<attachment id="ref"></attachment>ok go ahead'}
        self.graph.incoming.append(follow)
        self.now = ASK + 200
        self.worker.cycle()
        later = [entry for entry in self.ai.seen if entry[1] == 'ok go ahead']
        self.assertEqual([entry[0] for entry in later], ['classify', 'investigate'])
        self.assertNotIn(SUMMARY, json.dumps(later, default=str))   # Not in context, reply parent, history or notes.
        self.assertEqual(self.store.native_project_context('chat:chat', OWNER, 'deploy'), [])

    def test_f2_a_retained_reply_reviewed_after_a_restart_never_reads_the_sent_summary(self):
        self.ask()
        self.worker.auto_send = False
        self.graph.incoming.append(eng.message('go', OWNER, ASK + 60, 'ok go ahead'))
        self.now = ASK + 200
        self.worker.cycle()
        key = self.store.db.execute("SELECT key FROM messages WHERE source_id='go'").fetchone()[0]
        self.assertEqual(self.store.get(key)['state'], 'draft')
        self.store.update(key, 'prepared', privacy_digest=None, next_attempt=0)   # Retained: no _privacy_context.
        reviewed = []
        self.ai.review_reply_privacy = lambda question, reply, history, context=(), **extra: reviewed.append(context) or True
        self.worker.auto_send = True
        self.worker.cycle()
        (context,) = reviewed
        self.assertIn('did you receive messages from other people', json.dumps(context))   # The chat context was read.
        self.assertNotIn(SUMMARY, json.dumps(context))


if __name__ == '__main__':
    unittest.main()
