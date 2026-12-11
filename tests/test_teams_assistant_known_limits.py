"""The three known limits: a remembered Pause (L1), a stuck worker loop and repeated interruptions (L2), and tool
results the grounding review can read but nothing keeps (L3)."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import grounding, worker_watchdog
from teams_assistant.desktop_supervisor import PAUSED_FLAG, control
from teams_assistant.engine import Assistant
from teams_assistant.native_agent import NativeAgent, NativeAudit
from teams_assistant.state import Store
from test_teams_assistant_engine import TENANT, FakeGraph, FakeKnowledge, message
from test_teams_assistant_grounding import CLAIM, GroundingAI
from test_teams_assistant_native_agent import (OfflineBroker, Runner, fresh_listing, no_connections, no_overrides,
                                               no_prior_execution, passing_self_check)
from test_teams_assistant_supervisor import SupervisorBase

SECRET = 'ghp_' + 'c' * 36


class RememberedPauseTests(SupervisorBase):
    """L1: only the owner's Pause is remembered; only the owner's Start clears it."""
    def flag(self):
        return (self.path.parent / PAUSED_FLAG).exists()

    def test_pause_is_remembered_and_a_shortcut_or_logon_resume_stays_paused(self):
        self.controller.start()
        control(self.controller, 'pause')
        self.assertTrue(self.flag())
        self.assertTrue(self.children[0][1].terminated)
        control(self.controller, 'resume')
        self.assertEqual(self.spawned(), 1)
        self.controller.start()   # The owner's Start clears it.
        self.assertFalse(self.flag())
        self.assertEqual(self.spawned(), 2)

    def test_quit_close_and_crash_never_set_the_flag(self):
        self.controller.start()
        self.running()
        self.crash()
        self.controller.snapshot()
        self.controller.close()
        self.assertFalse(self.flag())
        control(self.controller, 'resume')
        self.assertEqual(self.spawned(), 2)

    def test_supervisor_restart_never_clears_a_remembered_pause(self):
        (self.path.parent / PAUSED_FLAG).write_text('paused\n', encoding='utf-8')
        self.controller.worker = self.controller._spawn('run', 'worker-desktop')
        self.controller.started = self.now
        self.running()
        self.crash()
        self.controller.snapshot()
        self.now += 5
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 2)
        self.assertTrue(self.flag())

    def test_pause_cancels_a_due_restart_and_still_stops_when_the_flag_cannot_be_written(self):
        self.controller.start()
        self.running()
        self.crash()
        self.assertTrue(self.controller.snapshot()['owned'])
        control(self.controller, 'pause')
        self.now += 400
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 1)
        self.controller.start()
        with patch('pathlib.Path.write_text', side_effect=OSError('read-only')):
            with self.assertRaises(OSError):
                control(self.controller, 'pause')
        self.assertIsNone(self.controller.worker)
        self.assertTrue(self.children[1][1].terminated)

    def test_an_owner_pause_or_quit_is_never_an_interruption_but_a_crash_is(self):
        from teams_assistant.profiles import state_directory
        store = Store(state_directory(self.path, self.controller._config()) / 'delivery.sqlite3', clock=lambda: self.now)
        self.addCleanup(store.close)
        for stop in (lambda: control(self.controller, 'pause'), self.controller.close):
            self.controller.start()
            self.running()
            worker_watchdog.mark(store, 'chat:chat:q1')   # The worker was answering when the owner stopped it.
            stop()
            self.assertIsNone(worker_watchdog.recover_interrupted(store))
        self.controller.start()
        self.running()
        worker_watchdog.mark(store, 'chat:chat:q1')
        self.crash()   # Not the owner: the mark the dead worker left still counts.
        self.controller.stop()
        self.assertEqual(worker_watchdog.recover_interrupted(store), 1)

    def test_pause_button_and_resume_use_the_remembering_commands(self):
        package = Path(__file__).resolve().parents[1] / 'scripts/teams_assistant'
        source = (package / 'desktop.py').read_text(encoding='utf-8')
        self.assertIn("text='Pause replies', command=lambda: self._command('pause')", source)
        self.assertIn("self._command('resume')", source)
        self.assertIn('control(self.controller, command)', (package / 'desktop_controller.py').read_text(encoding='utf-8'))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class LoopWatchdogTests(unittest.TestCase):
    def watchdog(self, limit=100):
        clock = Clock()
        return worker_watchdog.LoopWatchdog(limit, clock=clock, exit=MagicMock()), clock

    def wake(self, watchdog, clock, seconds=30):
        clock.now += seconds
        return watchdog.tick()

    def test_stall_limit_covers_the_longest_bounded_message(self):
        config = {'reply_behavior': {'native_timeout_seconds': 1800, 'native_chat_timeout_seconds': 600}, 'provider_timeout': 120}
        self.assertEqual(worker_watchdog.stall_limit(config), 1800 + 8 * 120 + 8 * 300 + 600)

    def test_a_loop_that_stops_advancing_counts_as_stalled_after_the_limit(self):
        watchdog, clock = self.watchdog(100)
        self.assertFalse(self.wake(watchdog, clock))   # The start counts as progress.
        results = [self.wake(watchdog, clock) for _ in range(4)]
        self.assertEqual(results, [False, False, False, True])

    def test_progress_stamps_keep_a_healthy_long_answer_alive(self):
        watchdog, clock = self.watchdog(100)
        for _ in range(40):
            watchdog.stamp()
            self.assertFalse(self.wake(watchdog, clock))

    def test_a_sleeping_pc_never_looks_stalled(self):
        watchdog, clock = self.watchdog(100)
        self.wake(watchdog, clock)
        self.assertFalse(self.wake(watchdog, clock, seconds=7200))   # One wake after two hours asleep adds 35 s at most.
        self.assertFalse(self.wake(watchdog, clock, seconds=7200))
        self.assertEqual(watchdog.awake, 70)

    def test_the_watchdog_exits_with_code_3_and_writes_nothing(self):
        watchdog, clock = self.watchdog(10)
        waits = iter([False, False, False])
        watchdog.stopped = MagicMock(wait=lambda seconds: next(waits))
        clock_steps = iter([30, 30, 30])
        original = watchdog.tick

        def tick():
            clock.now += next(clock_steps)
            return original()
        watchdog.tick = tick
        watchdog.run()
        watchdog.exit.assert_called_once_with(3)


class InterruptedMessageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000
        self.store = Store(Path(self.temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.ingest_event('chat:chat', [{'id': 'q1', 'sender': 'colleague', 'question': 'Status?',
            'created': '1970-01-01T00:16:00+00:00', 'destination': {'kind': 'chat', 'chat_id': 'chat'}}])
        self.key = self.store.db.execute("SELECT key FROM messages WHERE source_id='q1'").fetchone()[0]

    def interrupted(self, state='generating'):
        self.store.update(self.key, state)
        worker_watchdog.mark(self.store, self.key)   # The worker died here.
        return worker_watchdog.recover_interrupted(self.store)

    def test_first_interruption_reruns_and_the_second_holds_the_message(self):
        self.assertEqual(self.interrupted(), 1)
        self.assertEqual(self.store.get(self.key)['state'], 'generating')   # bind() requeues it as before.
        self.assertIsNone(self.store.get_meta(worker_watchdog.IN_PROGRESS))
        self.assertEqual(self.interrupted(), 2)
        held = self.store.get(self.key)
        self.assertEqual((held['state'], held['last_error']), ('rejected', worker_watchdog.HELD_REASON))

    def test_a_finished_message_is_never_counted_and_a_sent_one_never_held(self):
        worker_watchdog.mark(self.store, self.key)
        worker_watchdog.finished(self.store)
        self.assertIsNone(worker_watchdog.recover_interrupted(self.store))
        self.interrupted('sent')
        self.interrupted('sent')
        self.assertEqual(self.store.get(self.key)['state'], 'sent')

    def test_a_locked_database_never_stops_the_loop(self):
        other = sqlite3.connect(self.store.path, timeout=0)
        self.addCleanup(other.close)
        worker_watchdog.mark(self.store, self.key)
        self.store.db.execute('PRAGMA busy_timeout=50')
        other.execute('BEGIN EXCLUSIVE')
        worker_watchdog.finished(self.store)   # Best effort: no exception reaches process()'s finally.
        worker_watchdog.mark(self.store, 'another')
        other.rollback()
        self.assertEqual(self.store.get_meta(worker_watchdog.IN_PROGRESS), self.key)   # Nothing was written.

    def test_process_marks_each_message_and_clears_it_after(self):
        calls = []
        graph = FakeGraph()
        worker = Assistant({'tenant_id': TENANT, 'send_mode': 'auto'}, graph, FakeKnowledge(), GroundingAI(), self.store,
                           clock=lambda: self.now)
        worker.initialize()
        worker.before_message = lambda key=None: calls.append(('before', key))
        worker.after_message = lambda key: calls.append(('after', key))
        self.now = 1100
        graph.incoming = [message('m1', when=1050)]
        worker.cycle()
        keys = [key for _, key in calls[0::2]]
        self.assertTrue(keys)
        self.assertEqual(calls, [entry for key in keys for entry in (('before', key), ('after', key))])

    def test_worker_start_counts_interruptions_and_runs_the_watchdog(self):
        import teams_reply
        store = MagicMock()
        store.counts.return_value = {}
        store.pending.return_value = []
        watchdog = MagicMock()
        runtime = MagicMock()
        runtime.status.return_value = {'state': 'running', 'error': None}
        with tempfile.TemporaryDirectory() as root, \
                patch.object(teams_reply.worker_watchdog, 'recover_interrupted') as recover, \
                patch.object(teams_reply.worker_watchdog, 'LoopWatchdog', return_value=watchdog), \
                patch.object(teams_reply, 'Assistant', return_value=MagicMock(errors={})), \
                patch.object(teams_reply, 'GraphClient'), patch.object(teams_reply, 'WebhookRuntime') as runtime_type:
            runtime_type.return_value.__enter__.return_value = runtime
            config = {'send_mode': 'auto', 'tenant_id': TENANT, 'client_id': '11111111-2222-3333-4444-555555555555'}
            self.assertEqual(teams_reply.run_worker(config, Path(root), MagicMock(), MagicMock(), MagicMock(), store,
                                                    once=True), 0)
        recover.assert_called_once_with(store)
        self.assertEqual(watchdog.start.call_count, 3)   # The loop's watchdog and one per answer lane.
        watchdog.stamp.assert_called()
        self.assertEqual(watchdog.stop.call_count, 3)


class ObservedToolResultTests(unittest.TestCase):
    """L3: tool output reaches only the grounding review, in memory, never persisted, logged or repaired with."""
    def test_claude_results_keep_text_blocks_only_drop_secrets_and_keep_the_last_eight(self):
        audit = NativeAudit('claude')
        for number in range(10):
            audit.feed({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 't%d' % number, 'name': 'Read', 'input': {'file_path': 'notes.md'}}]}})
            content = [{'type': 'text', 'text': ('result %d ' % number) + 'x' * 3000},
                       {'type': 'image', 'source': {'type': 'base64', 'data': 'BASE64IMAGEDATA'}}]
            if number == 9:
                content = 'token ' + SECRET
            audit.feed({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't%d' % number,
                                                                 'content': content}]}})
        observed = list(audit.observed)
        self.assertEqual([item['text'][:8] for item in observed], ['result %d' % number for number in range(1, 9)])
        self.assertTrue(all(len(item['text']) == 1500 and item['tool'] == 'Read' for item in observed))
        self.assertNotIn('BASE64IMAGEDATA', str(observed))
        self.assertNotIn(SECRET, str(observed))
        self.assertNotIn('result', json.dumps(audit.summary()))

    def test_codex_command_and_mcp_results_are_observed_web_search_has_none(self):
        audit = NativeAudit('codex')
        audit.feed({'type': 'item.completed', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'git log -1',
                                                       'exit_code': 0, 'aggregated_output': 'commit abc PROJ-12 fixed'}})
        audit.feed({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'mcp_tool_call', 'server': 'jira', 'tool': 'get',
                                                       'result': {'content': [{'type': 'text', 'text': 'PROJ-12 In Review'}]}}})
        audit.feed({'type': 'item.completed', 'item': {'id': 'w1', 'type': 'web_search', 'query': 'PROJ-12'}})
        self.assertEqual([item['text'] for item in audit.observed], ['commit abc PROJ-12 fixed', 'PROJ-12 In Review'])

    def test_a_native_run_keeps_observed_in_memory_only(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            project, private = base / 'project', base / 'private'
            project.mkdir()
            fresh_listing(private)
            for provider in ('codex', 'claude'):
                with self.subTest(provider=provider):
                    config = {'reply_behavior': {'native_execution': True, 'native_workspace': str(project),
                                                 'native_watched_repositories': []}}
                    agent = NativeAgent(config, provider, ['/fixture/' + provider], private, runner=Runner(),
                                        self_check=passing_self_check, broker=OfflineBroker,
                                        procedures=lambda question, limit, **_: [], home=base / 'home',
                                        memory_taint=base / 'taint.json', connection_check=no_connections,
                                        connection_overrides=no_overrides, execution_reader=no_prior_execution)
                    answer, sources, metadata = agent.investigate('Retest staging', request_id='observed-' + provider)
                    self.assertIn('PRIVATE_OUTPUT_CANARY', agent.observed[0]['text'])
                    self.assertNotIn('PRIVATE_OUTPUT_CANARY', json.dumps(metadata, default=str))
                    self.assertNotIn('PRIVATE_OUTPUT_CANARY', json.dumps([vars(item) for item in sources], default=str))
            stored = b''.join(path.read_bytes() for path in private.rglob('*') if path.is_file())
            self.assertNotIn(b'PRIVATE_OUTPUT_CANARY', stored)

    def row(self, **values):
        return {'reply_route': 'project', '_decision': 'answer', 'reply': 'ok',
                '_native_cached_result': ({}, [], {'audit': {'invoked_tools': ['jira'], 'tool_counts': {'jira': 1}}}), **values}

    def test_review_gets_tool_results_in_a_fenced_untrusted_block_a_restored_completion_none(self):
        knowledge = object()
        items = grounding.coordinator_evidence(knowledge, self.row(_observed=({'tool': 'jira', 'text': 'PROJ-12 In Review'},)))
        block = items[-1]
        self.assertEqual(block['id'], grounding.OBSERVED_ID)
        self.assertTrue(block['untrusted'].startswith('<<<UNTRUSTED TOOL RESULTS\n' + grounding.OBSERVED_NOTE))
        self.assertIn('PROJ-12 In Review', block['untrusted'])
        self.assertNotIn(grounding.OBSERVED_ID, str(grounding.coordinator_evidence(knowledge, self.row())))
        self.assertIn(grounding.OBSERVED_NOTE, grounding.REVIEW_POLICY)

    def test_repair_never_receives_tool_output_and_may_only_remove_or_soften(self):
        with tempfile.TemporaryDirectory() as temp:
            now = [1000]
            store = Store(Path(temp) / 'state.sqlite', clock=lambda: now[0])
            self.addCleanup(store.close)
            graph, ai = FakeGraph(), GroundingAI()
            ai.verdict = {'safe': True, 'grounded': False, 'unsupported': [CLAIM]}
            ai.native, ai.observed = True, ({'tool': 'jira', 'text': 'PROJ-12 In Review'},)
            worker = Assistant({'tenant_id': TENANT, 'send_mode': 'auto'}, graph, FakeKnowledge(), ai, store, clock=lambda: now[0])
            worker.initialize()
            now[0] = 1100
            graph.incoming = [message('q1')]
            with patch.object(grounding, 'native_metadata', return_value={'audit': {'invoked_tools': ['jira']}}):
                worker.cycle()
        self.assertIn(grounding.OBSERVED_ID, [item['id'] for item in ai.reviews[0]['evidence']])
        self.assertNotIn(grounding.OBSERVED_ID, str(ai.repairs[0]['evidence']))
        self.assertNotIn('PROJ-12 In Review', str(ai.repairs[0]))
        self.assertIn('only remove these unsupported claims or soften them', grounding.REPAIR_NOTE)

    def test_provider_reads_observed_from_this_run_only(self):
        from teams_assistant.provider import LocalAI
        from test_teams_assistant_provider import Registry

        class Agent:
            def __init__(self, *args, **kwargs):
                self.observed = [{'tool': 'Read', 'text': 'seen'}]

            def investigate(self, *args, **kwargs):
                return {'decision': 'answer', 'reply': 'ok'}, [], {}
        ai = LocalAI({}, registry=Registry(('claude',)))
        knowledge = type('Knowledge', (), {'action_state': Path(tempfile.gettempdir())})()
        with patch('teams_assistant.native_agent.NativeAgent', Agent), \
                patch.object(ai, '_execution_context', return_value={'read_only': False}), \
                patch.object(ai, '_codex_brain_ready', return_value=False), \
                patch.object(ai, '_select', return_value=('claude', ['/trusted/claude'])), \
                patch.object(ai, '_tool_server', return_value=None):
            result = ai._native_run('Status?', knowledge, [], images=(), context=(), learned_context=(), project_context=(),
                                    request_id='r1', requester=None)
        self.assertEqual(result.observed, ({'tool': 'Read', 'text': 'seen'},))   # On this run's result, never the provider.
        self.assertFalse(hasattr(ai, 'last_observed'))


if __name__ == '__main__':
    unittest.main()
