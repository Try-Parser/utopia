"""Acknowledgement follow-ups reply as conversation; one deterministic failure never re-queues forever.

Built on the live message that failed 8 times (2026-11-03): an uncited decision=answer was rejected with
"A project answer requires successful investigation evidence." and the row re-queued forever.
"""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop_diagnostics import retry_reason
from teams_assistant.engine import Assistant, REPEATED_FAILURE_LIMIT, generation_failure
from teams_assistant.provider import SYSTEM, LocalAI, ProviderError, ProviderUnavailable
from teams_assistant.state import Store
import test_teams_assistant_provider as provider_tests
from test_teams_assistant_provider import Registry
from test_teams_assistant_provider import SequenceRunner
from test_teams_assistant_engine import TENANT, FakeAI, FakeGraph, FakeKnowledge, message

SAM = ('Please disregard my last note: the planning sync (PSYNC) moved to after the demo, '
        'and you already joined it.')
EVIDENCE = 'A project answer requires successful investigation evidence.'


class UncitedAnswerTests(unittest.TestCase):
    def investigate(self, *values, sources=True):
        fixture = provider_tests.LocalProviderTests('test_investigation_fails_over_only_when_no_owner_action_was_begun')
        self.addCleanup(fixture.doCleanups)
        runner = SequenceRunner(*values)
        ai = LocalAI({'provider': 'claude'}, registry=Registry(), runner=runner)
        _, _, broker = fixture.investigation_fixture('claude', sources=sources)
        with patch('teams_assistant.investigation.Investigation', return_value=broker):
            return ai.investigate(SAM, object())[0], runner

    def test_classifier_guidance_names_acknowledgement_follow_ups(self):
        text = ' '.join(SYSTEM.split())
        for phrase in ("'ignore my previous message'", "'never mind'", "'noted'", "'the meeting moved'",
                       'is project_related=false unless it also asks for something'):
            self.assertIn(phrase, text)


class RepeatedFailureTests(unittest.TestCase):
    def test_same_failure_is_held_on_the_fourth_attempt_with_its_reason(self):
        previous, states = None, []
        for _attempt in range(REPEATED_FAILURE_LIMIT):
            state, previous = generation_failure(ProviderError(EVIDENCE), previous)
            states.append(state)
        self.assertEqual(states, ['queued'] * (REPEATED_FAILURE_LIMIT - 1) + ['rejected'])
        self.assertEqual(retry_reason(previous), EVIDENCE.rstrip('.'))
        first = generation_failure(ProviderError(EVIDENCE), None)[1]
        self.assertEqual(first, f'Reply generation unavailable ({EVIDENCE}); retry scheduled')

    def test_a_different_failure_restarts_the_count(self):
        _, previous = generation_failure(ProviderError(EVIDENCE), None)
        _, previous = generation_failure(ProviderError(EVIDENCE), previous)
        state, previous = generation_failure(ProviderError('Provider returned an invalid answer.'), previous)
        self.assertEqual((state, previous.endswith('; retry scheduled')), ('queued', True))

    def test_availability_and_internal_failures_keep_retrying(self):
        for error in (ProviderUnavailable('Codex is out of credits.'), ValueError('private detail')):
            previous = None
            for _attempt in range(REPEATED_FAILURE_LIMIT + 3):
                state, previous = generation_failure(error, previous)
                self.assertEqual(state, 'queued')
            self.assertNotIn('private detail', previous)


class EngineRetryBudgetTests(unittest.TestCase):
    class FailingAI(FakeAI):
        error = ProviderError(EVIDENCE)
        def answer(self, *args, **kwargs):
            self.calls += 1
            raise self.error

    def run_cycles(self, error, cycles):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        clock = {'now': 1000}
        store = Store(Path(temp.name) / 'state.sqlite', clock=lambda: clock['now'])
        self.addCleanup(store.close)
        graph, ai = FakeGraph(), self.FailingAI()
        ai.error = error
        worker = Assistant({'tenant_id': TENANT, 'send_mode': 'auto'}, graph, FakeKnowledge(), ai, store, clock=lambda: clock['now'])
        worker.initialize()
        clock['now'] = 1100
        graph.incoming = [message(text=SAM, when=1101)]
        clock['now'] += 2
        for _cycle in range(cycles):
            worker.cycle()
            row = dict(store.db.execute('SELECT * FROM messages').fetchone())
            clock['now'] = max(clock['now'], row['next_attempt']) + 1
        return row, ai, graph

    def test_engine_holds_the_row_as_not_sent_after_four_identical_failures(self):
        row, ai, graph = self.run_cycles(ProviderError(EVIDENCE), REPEATED_FAILURE_LIMIT + 3)
        self.assertEqual((row['state'], row['attempts'], ai.calls), ('rejected', REPEATED_FAILURE_LIMIT, REPEATED_FAILURE_LIMIT))
        self.assertEqual(retry_reason(row['last_error']), EVIDENCE.rstrip('.'))
        self.assertEqual(graph.sent, [])

    def test_engine_keeps_retrying_provider_availability_failures(self):
        row, ai, _ = self.run_cycles(ProviderUnavailable('Claude usage limit reached.'), REPEATED_FAILURE_LIMIT + 2)
        self.assertEqual((row['state'], ai.calls), ('queued', REPEATED_FAILURE_LIMIT + 2))


if __name__ == '__main__':
    unittest.main()


class EngineGeneralRouteTests(unittest.TestCase):
    class InvestigatingAI(LocalAI):
        """LocalAI surface only: classify routes to project, investigate returns the general fallback."""
        def __init__(self, decision='general'):
            self.selected_provider, self.decision, self.config = 'claude', decision, {}
        def pin(self, provider=None):
            return 'claude'
        def native_cached_completion(self, *args, **kwargs):
            return None
        def classify(self, question, history=(), **kwargs):
            return {'project_related': True, 'query': question, 'private_ask': 'none'}
        def investigate(self, question, knowledge, history=(), **kwargs):
            return {'decision': self.decision, 'reply': 'Got it, thanks for the update.', 'source_ids': []}, []

    def deliver(self, ai, **behavior):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        clock = {'now': 1000}
        store = Store(Path(temp.name) / 'state.sqlite', clock=lambda: clock['now'])
        self.addCleanup(store.close)
        graph = FakeGraph()
        config = {'tenant_id': TENANT, 'send_mode': 'auto', 'reply_behavior': {'acknowledgement': False, **behavior}}
        worker = Assistant(config, graph, FakeKnowledge(), ai, store, clock=lambda: clock['now'])
        worker.initialize()
        clock['now'] = 1100
        graph.incoming = [message(text=SAM, when=1101)]
        clock['now'] += 2
        worker.cycle()
        return dict(store.db.execute('SELECT * FROM messages').fetchone()), graph
