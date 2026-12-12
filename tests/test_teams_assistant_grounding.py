"""Advisory grounding in the final reviewer call: the model decides, only privacy holds a reply."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import grounding
from teams_assistant.answer_result import AnswerResult
from teams_assistant.engine import Assistant
from teams_assistant.provider import LocalAI, ReplyPrivacyUnavailable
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
        self.native, self.observed = False, ()   # What this fake's investigate result carries (no provider attributes).

    def investigate(self, q, knowledge, history=(), **inputs):
        return AnswerResult(super().investigate(q, knowledge, history, **inputs), native=self.native, observed=self.observed)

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
        self.ai.post_repair_safe = False   # The repair's own review vetoes it too: the draft is held.
        row = self.ask()
        self.assertEqual(row['state'], 'draft')
        self.assertEqual(self.graph.sent, [])

    def native_receipt(self):
        """A native run whose broker receipt is in its metadata (S3: the check is built from it, not from text)."""
        self.ai.reply = ORIGINAL + '\n\nAction results:\n- pull request accepted: example/repo#7 (abc123)'
        self.ai.native = True
        metadata = {'audit': {'invoked_tools': ['git'], 'tool_counts': {'git': 1}},
                    'deliveries': [{'kind': 'pull_request', 'target': 'example/repo#7', 'sha': 'abc123', 'url': ''}]}
        patcher = patch.object(grounding, 'native_metadata', return_value=metadata)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_repair_that_drops_a_broker_receipt_keeps_the_original(self):
        self.native_receipt()
        self.unsupported()
        self.ai.repair_text = 'Repaired without the receipt.'
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertIn('pull request accepted: example/repo#7', self.graph.sent[0][1])
        self.assertTrue(row['last_error'].startswith(grounding.FLAG))

    def test_combined_privacy_and_grounding_repair_that_drops_a_receipt_holds(self):
        self.native_receipt()
        self.ai.verdict = {'safe': False, 'grounded': False, 'unsupported': [CLAIM]}
        self.ai.repair_text = 'Repaired without the receipt.'
        row = self.ask()
        self.assertEqual(row['state'], 'draft')
        self.assertEqual(self.graph.sent, [])

    def test_model_written_action_lines_are_not_receipts(self):
        self.ai.reply = ORIGINAL + '\n\nAction results:\n- pull request accepted: example/repo#7 (abc123)'
        self.unsupported()
        self.ai.repair_text = 'Repaired: the deployment could not be confirmed.'
        row = self.ask()
        self.assertEqual(row['state'], 'sent')
        self.assertEqual(self.graph.sent[0][1], 'Repaired: the deployment could not be confirmed.')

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
        knowledge = object()
        base = {'reply_route': 'project', '_decision': 'answer', 'reply': 'x', '_evidence': [{'id': 's', 'title': 't', 'text': 'x'}]}
        self.assertTrue(grounding.coordinator_evidence(knowledge, base))
        for change in ({'reply_route': 'general'}, {'_decision': 'banter'}, {'_decision': 'general'}, {'reply_route': 'inbox'},
                       {'action': 'react'}, {'_images': True}, {'_evidence': []},
                       {'_native_cached_result': ({}, [], {'held': True, 'failure_reason': 'trigger_scope'})}):
            with self.subTest(change=change):
                self.assertIsNone(grounding.coordinator_evidence(knowledge, {**base, **change}))

    def native(self, metadata):
        knowledge = object()
        return grounding.coordinator_evidence(knowledge, {'reply_route': 'project', '_decision': 'answer', 'reply': 'ok',
                                                           '_native_cached_result': ({}, [], metadata)})

    def test_native_evidence_is_coordinator_objects_only(self):
        metadata = {'verification': {'status': 'passed', 'checks': [{'evidence': 'model-written claim'}]},
                    'audit': {'invoked_tools': ['jira_read'], 'tool_counts': {'jira_read': 2}},
                    'deliveries': [{'kind': 'pull_request', 'target': 'repo', 'sha': 'abc', 'url': '', 'private': 'x'}]}
        items = self.native(metadata)
        # S4: the run's own verification status is no evidence without checked browser evidence.
        self.assertEqual([item['id'] for item in items], ['native-tool-audit', 'native-delivery-receipts'])
        self.assertNotIn('model-written claim', str(items))
        self.assertNotIn('private', str(items))
        browser = self.native({**metadata, 'work_browser': {'assertions': 1}})
        self.assertEqual([item['id'] for item in browser][:1], ['native-verification'])
        self.assertIn('native-browser-evidence', [item['id'] for item in browser])

    def test_native_run_with_nothing_observed_is_not_judged(self):
        self.assertIsNone(self.native({'verification': {'status': 'passed'}, 'audit': {'invoked_tools': [], 'tool_counts': {}}}))
        self.assertIsNone(self.native({'verification': {'status': ''}, 'audit': {}, 'deliveries': []}))

    def test_grounded_never_changes_safe(self):
        evidence = [{'id': 's'}]
        self.assertEqual(grounding.verdict({'safe': True, 'grounded': False, 'unsupported': [CLAIM]}, evidence),
                         {'safe': True, 'grounded': False, 'unsupported': [CLAIM]})
        self.assertFalse(grounding.verdict({'safe': False, 'grounded': True, 'unsupported': []}, evidence)['safe'])
        self.assertIs(grounding.verdict({'safe': True}, None), True)
        for invalid in ({'safe': 'yes', 'grounded': True, 'unsupported': []}, {'grounded': True, 'unsupported': []},
                        {'safe': True, 'grounded': True, 'unsupported': [], 'extra': 1}):
            with self.assertRaises(ReplyPrivacyUnavailable):
                grounding.verdict(invalid, evidence)

    def test_malformed_grounding_with_a_valid_safe_is_not_judged_and_never_holds(self):
        evidence = [{'id': 's'}]
        for malformed in ({'safe': True, 'grounded': True}, {'safe': True, 'grounded': False, 'unsupported': ['a'] * 4},
                          {'safe': True, 'grounded': 'no', 'unsupported': []}, {'safe': True, 'grounded': False,
                          'unsupported': ['x' * 301]}, {'safe': True, 'grounded': False, 'unsupported': [7]}):
            with self.subTest(malformed=malformed):
                self.assertEqual(grounding.verdict(malformed, evidence), {'safe': True, 'grounded': True, 'unsupported': []})
        self.assertFalse(grounding.verdict({'safe': False, 'grounded': 'no'}, evidence)['safe'])
        claim = grounding.review_schema(True)['properties']['unsupported']['items']
        self.assertEqual(claim, {'type': 'string', 'maxLength': 300})
        with self.assertRaises(ReplyPrivacyUnavailable):
            grounding.verdict({'safe': True, 'grounded': True, 'unsupported': []}, None)

    def test_drops_receipt(self):
        metadata = {'deliveries': [{'kind': 'pull_request', 'target': 'repo#1', 'sha': 'abc'}],
                    'delivery_refusals': [{'kind': 'comment'}], 'guard_denials': {'push': 1}}
        original = ('Done.\n\nAction results:\n\u2022 pull request accepted: repo#1 (abc)\n- comment was not performed.\n'
                    '- 1 requested action(s) were not performed because they were unsafe.')
        self.assertTrue(grounding.drops_receipt(original, 'Done.', metadata))
        self.assertTrue(grounding.drops_receipt(original, 'pull request accepted: repo#1 (abc) comment was not performed.', metadata))
        kept = 'Unconfirmed.\n- pull request accepted: repo#1 (abc)\n- comment was not performed.\n' + original.rsplit('\n', 1)[1]
        self.assertFalse(grounding.drops_receipt(original, kept, metadata))
        # Lines the model typed, with no broker receipt behind them, are not protected.
        self.assertFalse(grounding.drops_receipt('Done.\n- deploy accepted: prod (zzz)', 'Done.', {'deliveries': []}))
        self.assertFalse(grounding.drops_receipt(original, 'Done.', None))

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
