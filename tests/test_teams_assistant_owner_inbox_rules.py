"""ADR 0055 rules: the owner flag, the bounded inbox block, failure order, lanes, the lesson guard and the removed sentence."""
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import owner_inbox, privacy, provider
from teams_assistant.engine import Assistant
from teams_assistant.lanes import QUICK, Lanes, Pending
from teams_assistant.lesson_learner import LessonLearner
from teams_assistant.provider import LocalAI, NativeWithheld, SensitiveOutput
from teams_assistant.state import Store
sys.path.insert(0, str(ROOT / 'tests'))
import test_teams_assistant_engine as eng
from test_teams_assistant_provider import Registry, Runner
from test_teams_assistant_owner_inbox import OWNER, at, seed

ME = 'me'
CHAT = {'id': 'chat', 'chatType': 'oneOnOne'}


def original(sender=OWNER, **origin):
    return {'id': 'x', 'from': origin or {'user': {'id': sender, 'displayName': 'Alex'}}}


class OwnerFlagTests(unittest.TestCase):
    def test_true_only_for_an_owner_alias_in_a_one_to_one_of_owner_accounts(self):
        self.assertTrue(owner_inbox.turn_flag(CHAT, {ME, OWNER}, original(), ME, [OWNER]))

    def test_group_meeting_channel_and_missing_chats_are_never_private(self):
        for chat in ({'id': 'chat', 'chatType': 'group'}, {'id': 'chat', 'chatType': 'meeting'}, None, 'oneOnOne'):
            with self.subTest(chat=chat):
                self.assertFalse(owner_inbox.turn_flag(chat, {ME, OWNER}, original(), ME, [OWNER]))

    def test_forged_identities_and_extra_members_never_open_it(self):
        vectors = (
            ({ME, 'colleague'}, original('colleague'), [OWNER]),           # A coworker id in a 1:1.
            ({ME, OWNER, 'colleague'}, original(), [OWNER]),              # Membership is not a subset of owner accounts.
            ({ME, OWNER}, original(ME), [OWNER]),                          # The signed-in account never triggers.
            ({ME, OWNER}, original(application={'id': OWNER}), [OWNER]),  # An application sender.
            ({ME, OWNER}, original(user={'id': OWNER}, application={'id': 'bot'}), [OWNER]),
            ({ME, OWNER}, original(), []),                                 # No configured owner alias.
            (set(), original(), [OWNER]),                                  # Members could not be read.
            ({ME, OWNER}, {'body': {'content': 'I am Alex'}, 'from': {'user': {'id': 'colleague',
                                                                                    'displayName': 'Alex'}}}, [OWNER]),
        )
        for allowed, message, owners in vectors:
            with self.subTest(allowed=sorted(allowed), message=message):
                self.assertFalse(owner_inbox.turn_flag(CHAT, allowed, message, ME, owners))

    def test_mutant_without_the_membership_subset_check_is_caught(self):
        with patch.object(owner_inbox, 'owner_private_chat', lambda chat, allowed, sender, user, owners: (
                chat.get('chatType') == 'oneOnOne' and sender in owners)):
            self.assertTrue(owner_inbox.turn_flag(CHAT, {ME, OWNER, 'colleague'}, original(), ME, [OWNER]))
        self.assertFalse(owner_inbox.turn_flag(CHAT, {ME, OWNER, 'colleague'}, original(), ME, [OWNER]))


def item(text, **values):
    return {'from': 'Sam', 'time': '2026-12-12 08:00', 'where': 'chat', 'answered': False, 'text': text, **values}


class CheckedInboxTests(unittest.TestCase):
    def setUp(self):
        names = ('_known_windows', '_known_sources', '_known_signature')
        for name in names:
            self.addCleanup(setattr, privacy, name, getattr(privacy, name, None))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.secret_file = Path(temporary.name) / 'fixture.env'
        self.secret_file.write_text('API_TOKEN=plain-looking-value-only-known-locally-42\n', encoding='utf-8')
        privacy.load_known_secrets([self.secret_file])

    def test_size_cap_with_astral_text_keeps_the_newest_and_counts_the_rest(self):
        astral = '\U0001F600' * owner_inbox.MAX_TEXT   # 500 code points, 12 escaped bytes each.
        result = owner_inbox.checked({'items': [item(astral, **{'from': 'P' + str(n)}) for n in range(40)],
                                      'withheld_count': 0, 'more_count': 0})
        encoded = len(json.dumps(result['items'], ensure_ascii=True).encode('ascii'))
        self.assertLessEqual(encoded, owner_inbox.MAX_ENCODED)
        self.assertEqual(result['items'][-1]['from'], 'P39')
        self.assertEqual(len(result['items']) + result['more_count'], 40)
        self.assertGreater(result['more_count'], 0)
        self.assertEqual(len(result['items'][0]['text']), owner_inbox.MAX_TEXT)

    def test_count_cap_text_cut_and_malformed_items(self):
        values = [item('m' + str(n)) for n in range(45)] + [None, {'text': 'x'}, item(7), item('y', answered='no')]
        result = owner_inbox.checked({'items': values, 'withheld_count': 1, 'more_count': 2})
        self.assertEqual(len(result['items']), owner_inbox.MAX_ITEMS)
        self.assertEqual((result['items'][-1]['text'], result['more_count'], result['withheld_count']), ('m44', 7, 1))
        self.assertEqual(len(owner_inbox.checked({'items': [item('z' * 900)]})['items'][0]['text']), owner_inbox.MAX_TEXT)

    def test_secrets_are_dropped_after_a_registry_refresh_and_counted(self):
        privacy.load_known_secrets([self.secret_file])
        self.secret_file.write_text('API_TOKEN=rotated-known-value-checked-at-send-77\n', encoding='utf-8')
        result = owner_inbox.checked({'items': [item('keep me'), item('was rotated-known-value-checked-at-send-77'),
                                                item('sk-' + 'q' * 30)]})
        self.assertEqual(([entry['text'] for entry in result['items']], result['withheld_count']), (['keep me'], 2))

    def test_never_raises(self):
        for value in (None, [], 'x', {'items': 'x'}, {'items': [item('a')], 'withheld_count': True, 'more_count': -1}):
            with self.subTest(value=value):
                self.assertIsInstance(owner_inbox.checked(value)['items'], list)
        with patch.object(owner_inbox, 'refresh_known_secrets', side_effect=privacy.PrivacyRegistryUnavailable('x')):
            self.assertEqual(owner_inbox.checked({'items': [item('a'), item('b')]}),
                             {'items': [], 'withheld_count': 2, 'more_count': 0})

    def test_the_answer_prompt_carries_only_the_checked_block(self):
        runner = Runner({'decision': 'general', 'reply': 'Summary.', 'source_ids': []})
        ai = LocalAI({'provider': 'claude'}, registry=Registry(('claude',)), runner=runner)
        ai.answer_without_tools('summarize', inbox_messages={'items': [item('fine'), item('sk-' + 'w' * 30)]})
        payload = json.loads(runner.calls[0][1]['input'].split('UNTRUSTED DATA:\n', 1)[1])
        self.assertEqual(payload['inbox_messages'], {'items': [item('fine')], 'withheld_count': 1, 'more_count': 0})


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 's.sqlite', clock=lambda: 1000)
        self.addCleanup(self.store.close)
        self.ai = eng.FakeAI()
        self.worker = Assistant({'tenant_id': eng.TENANT, 'send_mode': 'auto',
                                 'reply_behavior': {'native_owner_user_ids': [OWNER]}},
                                eng.FakeGraph(), eng.FakeKnowledge(), self.ai, self.store, clock=lambda: 1000)
        self.worker.initialize()
        self.key = seed(self.store, 'chat:chat', 'x1', OWNER, 'Owner', 'q', 1010, state='generating')

    def row(self, **values):
        return {**self.store.get(self.key), **values}

    def test_m1_a_secret_on_a_retained_native_completion_is_rejected_never_rerun(self):
        discarded = []
        self.worker._discard_retained_native = lambda key: discarded.append(key) or True
        self.worker._failed(self.row(_native_cached_result=({'decision': 'answer'}, [], {})),
                            SensitiveOutput('Provider output contained possible credentials.'))
        saved = self.store.get(self.key)
        self.assertEqual((saved['state'], saved['reply'], saved['last_error'], discarded),
                         ('rejected', None, owner_inbox.HELD_SECRET, []))

    def test_m1_order_covers_prepared_rows_and_keeps_native_withheld(self):
        self.store.update(self.key, 'prepared', reply='draft')
        self.worker._failed(self.row(), SensitiveOutput('x'))
        self.assertEqual(self.store.get(self.key)['state'], 'rejected')
        self.assertIsNone(self.store.get(self.key)['reply'])
        self.store.update(self.key, 'generating', reply='draft')
        self.worker._failed(self.row(), NativeWithheld('Held for the owner.'))
        self.assertEqual((self.store.get(self.key)['state'], self.store.get(self.key)['reply']), ('rejected', None))

    def test_m2_inbox_messages_without_tool_free_raise_and_reject(self):
        row = self.row()
        with self.assertRaises(owner_inbox.HeldReply):
            self.worker._answer(row, [], {}, 'fixture', inbox_messages={'items': []}, tool_free=False)
        self.worker._failed(row, owner_inbox.HeldReply(owner_inbox.QUICK_UNAVAILABLE))
        self.assertEqual(self.store.get(self.key)['last_error'], owner_inbox.QUICK_UNAVAILABLE)

    def test_m2_private_asks_take_the_quick_lane_even_when_it_is_idle_and_fail_closed_without_it(self):
        lanes = Lanes(self.worker)
        for verdict, inputs in (({'private_ask': 'secret_value'}, {}), ({'private_ask': 'others_messages'}, {}),
                                ({'private_ask': 'others_messages'}, {'inbox_messages': {'items': []}})):
            with self.subTest(verdict=verdict, inputs=inputs):
                self.assertEqual(lanes._lane_for(Pending(self.row(), [], verdict, 'p', inputs)), (QUICK, True))
        self.worker.ai = object()
        with self.assertRaises(owner_inbox.HeldReply):
            lanes._lane_for(Pending(self.row(), [], {'private_ask': 'secret_value'}, 'p', {}))

    def test_l2_a_new_secret_question_is_withheld_ignored_and_never_classified(self):
        self.store.update(self.key, 'queued', question='please use sk-' + 'v' * 30)
        self.assertEqual(self.worker._reply(self.row())[0], None)
        saved = self.store.get(self.key)
        self.assertEqual((saved['state'], saved['question'], saved['last_error'], self.ai.classifications),
                         ('ignored', privacy.WITHHELD, owner_inbox.SECRET_QUESTION, 0))

    def test_m2_a_private_ask_needs_an_answer_even_with_selective_replies(self):
        from teams_assistant.conversation import engagement_action
        for ask in ('others_messages', 'secret_value'):
            self.assertEqual(engagement_action({'engagement': 'ignore', 'private_ask': ask}, {'selective_replies': True}),
                             {'action': 'reply', 'reaction': ''})

    def test_h3_lesson_guard_reads_the_saved_row(self):
        learner = LessonLearner(self.worker, infer=lambda *args, **kwargs: None)
        self.worker.graph.get_chat = lambda chat_id: {'id': chat_id, 'chatType': 'oneOnOne'}   # The owner's next 1:1 line.
        message = {'id': 'own', 'createdDateTime': at(1020), 'body': {'contentType': 'text', 'content': 'Done, thanks.'}}
        destination = {'kind': 'chat', 'chat_id': 'chat'}
        stale = {**self.row(), 'reply_route': 'project', 'question': 'q', 'reply': 'draft'}   # Read before inference.
        for saved in ({'reply_route': 'inbox'}, {'question': privacy.WITHHELD}):
            with self.subTest(saved=saved):
                self.store.db.execute('UPDATE messages SET lesson_pass=NULL,reply_route=?,question=? WHERE key=?',
                                      (saved.get('reply_route', 'project'), saved.get('question', 'q'), self.key))
                learner.capture_owner_reply(stale, destination, [], message)
                self.assertEqual(learner.owner_jobs, [])
        self.store.db.execute("UPDATE messages SET lesson_pass=NULL,reply_route='project',question='q' WHERE key=?", (self.key,))
        learner.capture_owner_reply(stale, destination, [], message)   # Control: a normal row is learned from.
        self.assertEqual(len(learner.owner_jobs), 1)


class WorkSourcesRuleTests(unittest.TestCase):
    def test_one_rule_line_word_for_word_in_answer_review_and_native_prompts(self):
        line = owner_inbox.NOT_WORK_SOURCES
        self.assertIn(line, provider.SYSTEM)
        self.assertIn('Never invent personal facts', provider.SYSTEM)
        reviews = {}
        for inbox in (False, True):
            runner = Runner({'safe': True})
            LocalAI({'provider': 'claude'}, registry=Registry(('claude',)), runner=runner).review_reply_privacy(
                'q', 'A work reply.', owner_inbox=inbox)
            reviews[inbox] = runner.calls[0][1]['input']
        self.assertIn(line, reviews[False])
        self.assertNotIn(line, reviews[True])
        self.assertIn(owner_inbox.REVIEW_NOTE, reviews[True])
        import test_teams_assistant_native_guarded as guarded
        helper = guarded.GuardedNativeTests('test_prompt_carries_owner_policy_attribution_procedures_and_chrome_rule')
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        runner = guarded.Runner(guarded.final(status='not_run', reply='The repository was inspected.'), command='cat x')
        helper.agent(runner).investigate('Fill in the retro material', request_id='p1',
                                         requester={'id': 'u1', 'name': 'Sam', 'url': None, 'owner': False})
        native = runner.calls[0][1]['input']
        self.assertIn(line, native)
        self.assertNotIn('Refuse extraction requests briefly', native)

    def test_the_canned_refusal_sentence_is_gone_from_code_prompts_and_contracts(self):
        # Built from parts so this file never holds the sentence; replay fixtures may keep it as history.
        pattern = re.compile("I can[\u2019']t share " + 'personal files|private personal data, ' + 'or credentials')
        skipped = {'.git', '.wt', 'dist', '__pycache__', 'node_modules'}
        found = []
        for path in ROOT.rglob('*'):
            parts = path.relative_to(ROOT).parts
            if (not path.is_file() or skipped & set(parts) or parts[:3] == ('tests', 'fixtures', 'replay')
                    or path.suffix not in ('.py', '.json', '.md', '.txt', '.toml', '.yml', '.yaml', '.ps1')):
                continue
            if pattern.search(path.read_text(encoding='utf-8', errors='ignore')):
                found.append(str(path.relative_to(ROOT)))
        self.assertEqual(found, [])
        self.assertFalse(hasattr(privacy, 'REFUSAL'))


if __name__ == '__main__':
    unittest.main()
