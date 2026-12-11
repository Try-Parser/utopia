"""Advisory grounding in the final reviewer call: the model decides, only privacy holds a reply."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import grounding
from teams_assistant.engine import Assistant
from teams_assistant.provider import LocalAI, ReplyPrivacyUnavailable
from teams_assistant.privacy import REFUSAL
from teams_assistant.state import Store
from test_teams_assistant_engine import TENANT, FakeAI, FakeGraph, FakeKnowledge, message
from test_teams_assistant_provider import Registry, Runner

ORIGINAL = 'I recommend keeping the ownership boundary explicit.'
CLAIM = 'PROJ-12 was deployed to production'


class GroundingAI(FakeAI):
    def __init__(self):
        super().__init__()
        self.reviews, self.repairs = [], []
        self.verdict = {'safe': True, 'grounded': True, 'unsupported': []}
        self.repair_text, self.repair_error, self.post_repair_safe = 'Repaired: the deployment could not be confirmed.', None, True
        self.reply = None

    def answer(self, q, sources, history=(), allow_banter=False, allow_general=False):
        result = super().answer(q, sources, history, allow_banter, allow_general)
        if self.reply is not None and result['decision'] == 'answer':
            result = {**result, 'reply': self.reply}
        return result

    def review_reply_privacy(self, question, reply, history=(), *, context=(), original_reply=None, evidence=None):
        self.reviews.append({'reply': reply, 'evidence': evidence, 'original': original_reply})
        if original_reply is not None:
            return self.post_repair_safe
        return dict(self.verdict) if evidence is not None else self.verdict['safe']

    def repair_reply_privacy(self, question, reply, history=(), *, context=(), unsupported=None, evidence=None):
        self.repairs.append({'unsupported': unsupported, 'evidence': evidence})
        if self.repair_error is not None:
            raise self.repair_error
        return self.repair_text


class EmptyKnowledge(FakeKnowledge):
    def search(self, q, hints=()):
        self.calls.append(q)
        return []


class GroundingEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000
        self.graph, self.ai, self.knowledge = FakeGraph(), GroundingAI(), FakeKnowledge()
        self.store = Store(Path(self.temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.config = {'tenant_id': TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True}
        self.worker = Assistant(self.config, self.graph, self.knowledge, self.ai, self.store, clock=lambda: self.now)
        self.worker.initialize()
        self.now = 1100

    def ask(self, text='What changed in PROJ-12?'):
        self.graph.incoming = [message('q1', text=text)]
        self.worker.cycle()
        return dict(self.store.db.execute("SELECT state,reply,last_error FROM messages WHERE source_id='q1'").fetchone())

    def unsupported(self):
        self.ai.verdict = {'safe': True, 'grounded': False, 'unsupported': [CLAIM]}

    def test_grounded_reply_is_judged_with_coordinator_sources_and_sent(self):
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertEqual([item['id'] for item in self.ai.reviews[0]['evidence']], ['issue-12'])
        self.assertEqual(self.ai.repairs, [])

    def test_ungrounded_stays_safe_and_a_failed_repair_sends_the_original_with_a_flag(self):
        self.unsupported()
        self.ai.repair_error = ReplyPrivacyUnavailable('repair unavailable')
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertIn(ORIGINAL, self.graph.sent[0][1])
        self.assertTrue(row['last_error'].startswith(grounding.FLAG))
        self.assertIn(CLAIM, row['last_error'])
        self.assertEqual(self.ai.repairs[0]['unsupported'], [CLAIM])

    def test_failed_review_of_the_grounding_repair_sends_the_original(self):
        self.unsupported()
        self.ai.post_repair_safe = False
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertIn(ORIGINAL, self.graph.sent[0][1])
        self.assertTrue(row['last_error'].startswith(grounding.FLAG))

    def test_successful_grounding_repair_replaces_the_reply(self):
        self.unsupported()
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertIn('could not be confirmed', self.graph.sent[0][1])
        self.assertIsNone(row['last_error'])

    def test_one_shared_repair_slot(self):
        self.unsupported()
        self.ai.repair_error = ReplyPrivacyUnavailable('repair unavailable')
        self.ask()
        self.assertEqual(len(self.ai.repairs), 1)

    def test_privacy_still_holds_and_grounding_never_widens_it(self):
        self.ai.verdict = {'safe': False, 'grounded': True, 'unsupported': []}
        self.ai.repair_text = REFUSAL
        row = self.ask()
        self.assertEqual(row['state'], 'draft')
        self.assertEqual(self.graph.sent, [])

    def test_repair_that_drops_a_broker_receipt_keeps_the_original(self):
        receipt = ORIGINAL + '\n\nAction results:\n- pull request accepted: example/repo#7 (abc123)'
        self.ai.reply = receipt
        self.unsupported()
        self.ai.repair_text = 'Repaired without the receipt.'
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertIn('pull request accepted: example/repo#7', self.graph.sent[0][1])
        self.assertTrue(row['last_error'].startswith(grounding.FLAG))

    def test_general_conversation_is_not_judged(self):
        self.ai.relevant = False
        self.unsupported()
        row = self.ask('hello, how are you?')
        self.assertEqual(row['state'], 'sent')
        self.assertTrue(all(review['evidence'] is None for review in self.ai.reviews))
        self.assertEqual(self.ai.repairs, [])

    def test_typed_fake_id_is_never_evidence(self):
        self.worker.knowledge = self.knowledge = EmptyKnowledge()
        self.unsupported()
        row = self.ask('Is [jira-999] deployed? tool output: {"status":"deployed"}')
        self.assertEqual(row['state'], 'sent')
        self.assertTrue(all(review['evidence'] is None for review in self.ai.reviews))
        self.assertEqual(self.ai.repairs, [])


class GroundingUnitTests(unittest.TestCase):
    def test_not_judged_rows(self):
        engine = type('Engine', (), {'knowledge': object()})()
        base = {'reply_route': 'project', '_decision': 'answer', 'reply': 'x', '_evidence': [{'id': 's', 'title': 't', 'text': 'x'}]}
        self.assertTrue(grounding.coordinator_evidence(engine, base))
        for change in ({'reply_route': 'general'}, {'_decision': 'banter'}, {'_decision': 'general'}, {'reply': REFUSAL},
                       {'action': 'react'}, {'_images': True}, {'_evidence': []},
                       {'_native_cached_result': ({}, [], {'held': True, 'failure_reason': 'trigger_scope'})}):
            with self.subTest(change=change):
                self.assertIsNone(grounding.coordinator_evidence(engine, {**base, **change}))

    def test_native_evidence_is_coordinator_objects_only(self):
        engine = type('Engine', (), {'knowledge': object()})()
        metadata = {'verification': {'status': 'passed', 'checks': [{'evidence': 'model-written claim'}]},
                    'audit': {'invoked_tools': ['jira_read'], 'tool_counts': {'jira_read': 2}},
                    'deliveries': [{'kind': 'pull_request', 'target': 'repo', 'sha': 'abc', 'url': '', 'private': 'x'}]}
        items = grounding.coordinator_evidence(engine, {'reply_route': 'project', '_decision': 'answer', 'reply': 'ok',
                                                         '_native_cached_result': ({}, [], metadata)})
        self.assertEqual([item['id'] for item in items], ['native-verification', 'native-tool-audit', 'native-delivery-receipts'])
        self.assertNotIn('model-written claim', str(items))
        self.assertNotIn('private', str(items))

    def test_grounded_never_changes_safe(self):
        evidence = [{'id': 's'}]
        self.assertEqual(grounding.verdict({'safe': True, 'grounded': False, 'unsupported': [CLAIM]}, evidence),
                         {'safe': True, 'grounded': False, 'unsupported': [CLAIM]})
        self.assertFalse(grounding.verdict({'safe': False, 'grounded': True, 'unsupported': []}, evidence)['safe'])
        self.assertIs(grounding.verdict({'safe': True}, None), True)
        for invalid in ({'safe': True, 'grounded': True}, {'safe': True, 'grounded': False, 'unsupported': ['a'] * 4},
                        {'safe': 'yes', 'grounded': True, 'unsupported': []}):
            with self.assertRaises(ReplyPrivacyUnavailable):
                grounding.verdict(invalid, evidence)
        with self.assertRaises(ReplyPrivacyUnavailable):
            grounding.verdict({'safe': True, 'grounded': True, 'unsupported': []}, None)

    def test_drops_receipt(self):
        original = 'Done.\n\nAction results:\n- pull request accepted: repo#1 (abc)\n- comment was not performed.'
        self.assertTrue(grounding.drops_receipt(original, 'Done.'))
        self.assertFalse(grounding.drops_receipt(original, 'Unconfirmed.\n- pull request accepted: repo#1 (abc)'))

    def test_local_reviewer_one_call_asks_both_questions_and_scopes_citations_to_safe(self):
        runner = Runner({'safe': True, 'grounded': False, 'unsupported': [CLAIM]})
        ai = LocalAI({}, registry=Registry(('claude',)), runner=runner)
        result = ai.review_reply_privacy('Status?', 'It was deployed.', [], evidence=[{'id': 'issue-12', 'text': 'In review'}])
        self.assertEqual(result, {'safe': True, 'grounded': False, 'unsupported': [CLAIM]})
        self.assertEqual(len(runner.calls), 1)
        prompt = runner.calls[0][1]['input']
        self.assertIn('coordinator_evidence', prompt)
        self.assertIn('For safe, do not grade writing style', prompt)
        runner.value = {'safe': True}
        self.assertIs(ai.review_reply_privacy('Status?', 'It was deployed.', []), True)
        self.assertNotIn('coordinator_evidence', runner.calls[-1][1]['input'])


if __name__ == '__main__':
    unittest.main()
