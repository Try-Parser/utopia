"""Dated work projection: no transcript, private path, tool or prompt leakage."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import work_activity as work
from teams_assistant.knowledge import Knowledge, Source


class WorkActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base / 'copilot'
        self.project.mkdir()
        self.sessions = self.base / 'codex-sessions'
        self.sessions.mkdir()
        self.now = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
        self.config = {'repositories': [{'root': str(self.project), 'name': 'WEB', 'aliases': ['copilot']}]}
        self.source = work.WorkActivity(self.config, {'codex': self.sessions}, lambda: self.now)

    def session(self, rows, name='work.jsonl', provider='codex', cwd=None):
        prefix = {'type': 'session_meta', 'payload': {'cwd': str(cwd or self.project)}} if provider == 'codex' else {'type': 'user', 'cwd': str(cwd or self.project), 'message': {'role': 'user', 'content': 'PROMPT_CANARY'}}
        path = self.sessions / name
        path.write_text('\n'.join(json.dumps(row) for row in [prefix, *rows]) + '\n', encoding='utf-8')
        os.utime(path, (self.now.timestamp(), self.now.timestamp()))
        return path

    def final(self, text, timestamp='2026-10-29T11:00:00Z', **extra):
        return {'type': 'response_item', 'timestamp': timestamp, 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final', 'content': [{'type': 'output_text', 'text': text}], **extra}}

    def test_today_final_reports_only_no_tools_prompts_analysis_or_stale_future(self):
        self.session([
            self.final('WEB billing recovery was implemented.'),
            self.final('STALE_CANARY', '2026-10-28T11:00:00Z'),
            self.final('FUTURE_CANARY', '2026-10-29T13:00:00Z'),
            self.final('ANALYSIS_CANARY', phase='analysis'),
            self.final('USER_CANARY', role='user'),
            {'type': 'response_item', 'timestamp': '2026-10-29T11:00:00Z', 'payload': {'type': 'function_call_output', 'output': 'TOOL_CANARY'}},
        ])
        result = self.source.search('What is your DSM?')
        text = repr(result)
        self.assertIn('WEB billing recovery', text)
        self.assertIn('not independently verified', text)
        for canary in ('STALE_CANARY', 'FUTURE_CANARY', 'ANALYSIS_CANARY', 'USER_CANARY', 'TOOL_CANARY', str(self.project), str(self.sessions)):
            self.assertNotIn(canary, text)
        self.assertEqual(result[0].url, '')
        self.assertEqual(self.source.status()['state'], 'available')

    def test_parent_workspace_only_linked_sentences_not_unrelated_projects(self):
        self.session([self.final('WEB billing retry work is ready. OTHER_PROJECT_CANARY uses a different feature.\nUnrelated private text.')], cwd=self.base)
        result = repr(self.source.search('DSM'))
        self.assertIn('WEB billing retry', result)
        self.assertNotIn('OTHER_PROJECT_CANARY', result)
        self.assertNotIn('Unrelated private', result)

    def test_unrelated_workspace_and_symlink_roots_are_never_accepted(self):
        unrelated = self.base / 'unrelated'
        unrelated.mkdir()
        self.session([self.final('WEB UNRELATED_SESSION_CANARY')], cwd=unrelated)
        self.assertNotIn('UNRELATED_SESSION_CANARY', repr(self.source.search('DSM')))
        linked = self.base / 'linked-sessions'
        linked.symlink_to(self.sessions, target_is_directory=True)
        source = work.WorkActivity(self.config, {'codex': linked}, lambda: self.now)
        self.assertEqual(source.search('DSM')[0].id, 'activity-unavailable-2026-10-29')
        self.assertEqual(source.status()['state'], 'partial')

    def test_claude_final_text_only_excludes_thinking_tools_and_private_content(self):
        row = {'type': 'assistant', 'timestamp': '2026-10-29T11:00:00Z', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'WEB tests reported passing.'}, {'type': 'thinking', 'thinking': 'THINKING_CANARY'}, {'type': 'tool_use', 'input': {'text': 'TOOL_CANARY'}}]}}
        final = {'type': 'assistant', 'timestamp': '2026-10-29T11:01:00Z', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'WEB tests reported passing.'}]}}
        self.session([row, final], provider='claude')
        source = work.WorkActivity(self.config, {'claude': self.sessions}, lambda: self.now)
        text = repr(source.search('DSM'))
        self.assertIn('WEB tests reported', text)
        self.assertNotIn('THINKING_CANARY', text)
        self.assertNotIn('TOOL_CANARY', text)
        self.session([self.final('WEB work\naccess_token=PRIVATE_CREDENTIAL_CANARY\nSee C:\\private\\secret.txt for details.')])
        text = repr(self.source.search('DSM'))
        self.assertNotIn('PRIVATE_CREDENTIAL_CANARY', text)
        self.assertNotIn('C:\\private', text)
        self.assertIn('[local path]', text)

    def test_current_codex_final_answer_and_claude_text_report_shapes(self):
        self.session([self.final('WEB final answer report', phase='final_answer')])
        self.assertIn('WEB final answer report', repr(self.source.search('DSM')))
        row = {'type': 'assistant', 'timestamp': '2026-10-29T11:00:00Z', 'message': {'role': 'assistant', 'stop_reason': None, 'content': [{'type': 'text', 'text': 'WEB current visible work report'}]}}
        self.session([row], name='claude.jsonl', provider='claude')
        source = work.WorkActivity(self.config, {'claude': self.sessions}, lambda: self.now)
        self.assertIn('WEB current visible work report', repr(source.search('DSM')))
        row['message']['content'].append({'type': 'thinking', 'thinking': 'PRIVATE_THINKING_CANARY'})
        self.session([row], name='claude.jsonl', provider='claude')
        result = repr(source.search('DSM'))
        self.assertNotIn('PRIVATE_THINKING_CANARY', result)
        self.assertNotIn('WEB current visible work report', result)

    def test_partial_budget_and_disabled_or_non_daily_avoid_scans(self):
        self.session([self.final('WEB bounded work report')])
        with patch.object(work, 'MAX_BYTES', 1):
            result = self.source.search('DSM')
        self.assertEqual(result[0].id, 'activity-unavailable-2026-10-29')
        self.assertTrue(self.source.status()['bounded'])
        with patch.object(self.source, '_files', side_effect=AssertionError('must not scan')):
            self.assertEqual(self.source.search('What is recursion?'), [])
            self.source.config['reply_behavior'] = {'daily_activity': False}
            self.assertEqual(self.source.search('DSM'), [])

    def test_documents_only_work_text_with_privacy_and_file_guards(self):
        (self.project / 'design.md').write_text('WEB durable billing recovery design.', encoding='utf-8')
        (self.project / 'private').mkdir()
        (self.project / 'private' / 'notes.md').write_text('billing PRIVATE_TREE_CANARY', encoding='utf-8')
        (self.project / 'credentials.md').write_text('billing CREDENTIAL_FILE_CANARY', encoding='utf-8')
        (self.project / 'notes.txt').write_text('billing\napi_key=SECRET_VALUE_CANARY\nC:\\Users\\Private\\file.md', encoding='utf-8')
        (self.project / 'personal.txt').write_text('billing PERSONAL_CANARY', encoding='utf-8')
        (self.project / 'not-supported.pdf').write_text('billing PDF_CANARY', encoding='utf-8')
        (self.project / 'linked.md').symlink_to(self.project / 'design.md')
        os.mkfifo(self.project / 'pipe.md')
        docs = self.source.documents('billing recovery')
        text = repr(docs)
        self.assertIn('durable billing recovery', text)
        for canary in ('PRIVATE_TREE_CANARY', 'CREDENTIAL_FILE_CANARY', 'SECRET_VALUE_CANARY', 'PERSONAL_CANARY', 'PDF_CANARY', str(self.project)):
            self.assertNotIn(canary, text)
        self.assertTrue(all(item.url == '' and item.origin == 'document' for item in docs))
        self.assertEqual(self.source.document_status['formats'], ['md', 'txt', 'rst', 'adoc'])

    def test_dsm_short_circuits_all_broad_sources_and_missing_is_honest(self):
        engine = Knowledge(self.config)
        engine.activity = self.source
        with patch.object(engine, '_local', side_effect=AssertionError('broad local scan')), patch.object(engine, '_credentials', side_effect=AssertionError('Jira access')), patch.object(engine.datadog, 'search', side_effect=AssertionError('Datadog access')):
            result = engine.search('what is your DSM now')
        self.assertEqual(result[0].id, 'activity-unavailable-2026-10-29')
        self.assertIn('Do not invent', result[0].text)
        self.assertEqual(engine.status()['activity']['reports'], 0)

    def test_explicit_work_folder_supplies_safe_notes_without_repository(self):
        folder = self.base / 'work-notes'
        folder.mkdir()
        (folder / 'release.adoc').write_text('WEB release uses rollback checkpoints.', encoding='utf-8')
        source = work.WorkActivity({'reply_behavior': {'work_folders': [str(folder)]}}, {}, lambda: self.now)
        docs = source.documents('rollback checkpoints')
        self.assertEqual(len(docs), 1)
        self.assertIn('rollback checkpoints', docs[0].text)
        self.assertNotIn(str(folder), repr(docs))

    def test_sensitive_multiline_key_path_and_deep_json_never_leak_or_crash(self):
        text = ('WEB rollback work.\n-----BEGIN PRIVATE KEY-----\n'  # ai-department-allow: private-key - inert PEM omission fixture.
                'PRIVATE_KEY_BODY_CANARY\n-----END PRIVATE KEY-----\n'
                'Read file:///C:/private/file.txt and /etc/private/config for details.')  # ai-department-allow: private-key ? inert PEM omission fixture.
        path = self.session([self.final(text)])
        with path.open('a', encoding='utf-8') as stream:
            stream.write('[' * 1100 + '0' + ']' * 1100 + '\n')
        os.utime(path, (self.now.timestamp(), self.now.timestamp()))
        result = repr(self.source.search('DSM'))
        for value in ('PRIVATE_KEY_BODY_CANARY', 'file://', '/etc/private', 'C:/private'):
            self.assertNotIn(value, result)
        self.assertIn('WEB rollback work', result)

    def test_partial_scan_with_reports_tells_answer_model_coverage_is_not_exhaustive(self):
        self.session([self.final('WEB billing report one')], name='first.jsonl')
        self.session([self.final('WEB release report two')], name='second.jsonl')
        with patch.object(work, 'MAX_SESSIONS', 1):
            sources = self.source.search('DSM')
        self.assertEqual(len(sources), 1)
        self.assertEqual(self.source.status()['state'], 'partial')
        self.assertTrue(sources[0].text.startswith('Coverage: bounded partial scan;'))
        self.assertIn("not exhaustive for 2026-10-29", sources[0].text)
        self.assertIn('Other activity may be missing', sources[0].text)
        self.assertIn('reported', sources[0].title)

    def test_output_report_limit_marks_partial_coverage(self):
        self.session([self.final(f'WEB distinct work report {number}') for number in range(9)])
        sources = self.source.search('DSM')
        self.assertEqual(len(sources), 8)
        self.assertEqual(self.source.status()['state'], 'partial')
        self.assertTrue(self.source.status()['bounded'])
        self.assertTrue(all(source.text.startswith('Coverage: bounded partial scan;') for source in sources))

    def test_discovery_and_tail_bounds_are_reported_partial(self):
        self.session([self.final('WEB work one')], name='one.jsonl')
        self.session([self.final('WEB work two')], name='two.jsonl')
        with patch.object(work, 'MAX_VISITED', 1):
            self.source.search('DSM')
        self.assertTrue(self.source.status()['bounded'])
        with patch.object(work, 'MAX_SESSIONS', 1):
            reports = self.source.search('DSM')
        self.assertTrue(self.source.status()['bounded'])
        self.assertEqual(len(reports), 1)

    def test_current_date_codex_directory_precedes_large_old_history(self):
        old = self.sessions / '2024' / '01' / '01'
        old.mkdir(parents=True)
        for number in range(40):
            (old / f'old-{number}.jsonl').write_text('{}\n', encoding='utf-8')
        today = self.sessions / '2026' / '10' / '29'
        today.mkdir(parents=True)
        original = self.session([self.final('WEB CURRENT_DAY_PRIORITY_CANARY')])
        original.rename(today / original.name)
        with patch.object(work, 'MAX_VISITED', 5):
            result = self.source.search('DSM')
        self.assertIn('CURRENT_DAY_PRIORITY_CANARY', repr(result))
        self.assertGreater(self.source.status()['bytes_scanned'], 0)

    def test_older_ongoing_session_is_read_even_when_current_date_directory_exists(self):
        today = self.sessions / '2026' / '10' / '29'
        older = self.sessions / '2026' / '10' / '27'
        today.mkdir(parents=True)
        older.mkdir(parents=True)
        current_file = self.session([self.final('WEB CURRENT_REPORT_CANARY')], name='current.jsonl')
        current_file.rename(today / current_file.name)
        ongoing_file = self.session([self.final('WEB OLDER_ONGOING_REPORT_CANARY')], name='ongoing.jsonl')
        ongoing_file.rename(older / ongoing_file.name)
        result = self.source.search('DSM')
        self.assertIn('CURRENT_REPORT_CANARY', repr(result))
        self.assertIn('OLDER_ONGOING_REPORT_CANARY', repr(result))
        self.assertEqual(len(result), 2)
        self.assertFalse(self.source.status()['bounded'])

    def test_discovery_leaves_reserved_time_for_extraction(self):
        self.session([self.final('WEB RESERVED_READ_CANARY')])
        original = self.source._files
        deadlines = []
        def collect(root, suffixes, deadline, **kwargs):
            deadlines.append(deadline)
            yield from original(root, suffixes, deadline, **kwargs)
        before = work.time.monotonic()
        with patch.object(self.source, '_files', side_effect=collect):
            result = self.source.search('DSM')
        self.assertIn('RESERVED_READ_CANARY', repr(result))
        self.assertLess(deadlines[0] - before, work.MAX_SECONDS * 0.6)

    def test_visible_codex_current_updates_and_uri_command_stages_are_safe_and_bound(self):
        def event(item):
            return {'type': 'event_msg', 'timestamp': '2026-10-29T11:00:00Z', 'payload': {'type': 'item_completed', 'item': item}}
        self.session([
            event({'type': 'AgentMessage', 'phase': 'commentary', 'content': [{'type': 'Text', 'text': 'WEB current work is durable billing recovery.'}]}),
            event({'type': 'CommandExecution', 'cwd': self.project.as_uri(), 'status': 'completed', 'command': 'RAW_COMMAND_CANARY', 'aggregated_output': 'RAW_OUTPUT_CANARY'}),
            event({'type': 'Reasoning', 'summary_text': 'REASONING_CANARY', 'raw_content': 'RAW_THOUGHT_CANARY'}),
            event({'type': 'FileChange', 'status': 'completed', 'changes': {'PRIVATE_PATH_CANARY': {'diff': 'RAW_DIFF_CANARY'}}}),
            {'type': 'response_item', 'timestamp': '2026-10-29T11:00:00Z', 'payload': {'type': 'agent_message', 'author': 'assistant', 'content': [{'type': 'input_text', 'text': 'INTERNAL_MESSAGE_CANARY'}]}},
        ])
        result = self.source.search('What work are we doing today?')
        text = repr(result)
        self.assertIn('current work is durable billing recovery', text)
        self.assertIn('Observed local command stage: ended', text)
        self.assertIn('visible work update', result[0].title)
        for canary in ('RAW_COMMAND_CANARY', 'RAW_OUTPUT_CANARY', 'REASONING_CANARY', 'RAW_THOUGHT_CANARY', 'RAW_DIFF_CANARY', 'PRIVATE_PATH_CANARY', 'INTERNAL_MESSAGE_CANARY', str(self.project), self.project.as_uri()):
            self.assertNotIn(canary, text)

    def test_parent_workspace_visible_updates_need_explicit_link_but_operation_cwd_binds(self):
        self.session([
            {'type': 'event_msg', 'timestamp': '2026-10-29T11:00:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'phase': 'commentary', 'content': [{'type': 'Text', 'text': 'WEB billing work is underway. UNRELATED_PROJECT_CANARY is a separate activity.'}]}}},
            {'type': 'event_msg', 'timestamp': '2026-10-29T11:01:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'CommandExecution', 'cwd': self.project.as_uri(), 'status': 'in_progress', 'command': 'PRIVATE_COMMAND'}}},
        ], cwd=self.base)
        text = repr(self.source.search('DSM'))
        self.assertIn('WEB billing work', text)
        self.assertIn('Observed local command stage: started', text)
        self.assertNotIn('UNRELATED_PROJECT_CANARY', text)
        self.assertNotIn('PRIVATE_COMMAND', text)

    def test_malformed_operation_uri_does_not_drop_later_visible_updates(self):
        self.session([
            {'type': 'event_msg', 'timestamp': '2026-10-29T11:00:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'CommandExecution', 'cwd': 'file://remote.invalid/private', 'status': 'completed'}}},
            {'type': 'event_msg', 'timestamp': '2026-10-29T11:01:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'phase': 'final_answer', 'content': [{'type': 'Text', 'text': 'WEB SURVIVING_VISIBLE_UPDATE_CANARY'}]}}},
        ])
        self.assertIn('SURVIVING_VISIBLE_UPDATE_CANARY', repr(self.source.search('DSM')))
        self.assertEqual(work._local_file_path('file:///C:/Work/project'), 'C:/Work/project')
        self.assertEqual(work._local_file_path('file:///workspace/project'), '/workspace/project')
        for value in ('file://remote.invalid/work', 'file:///work/%2e%2e/private', 'file:///work/%2fprivate', 'file:///work?secret=value', 'file:///work/%00'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                work._local_file_path(value)

    def test_generic_operation_stages_are_capped_and_mark_coverage_partial(self):
        rows = [{'type': 'event_msg', 'timestamp': f'2026-10-29T11:0{index}:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'CommandExecution', 'cwd': self.project.as_uri(), 'status': status}}} for index, status in enumerate(('completed', 'failed', 'in_progress'))]
        self.session(rows)
        result = self.source.search('DSM')
        self.assertEqual(len(result), 2)
        self.assertEqual(self.source.status()['state'], 'partial')
        self.assertTrue(all('Coverage: bounded partial scan' in source.text for source in result))

    def test_known_work_collection_fallback_keeps_visible_updates_without_project_alias(self):
        event = {'type': 'event_msg', 'timestamp': '2026-10-29T11:00:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'phase': 'commentary', 'content': [{'type': 'Text', 'text': 'The assistant backend is being investigated for delayed replies.'}]}}}
        self.session([event], cwd=self.base)
        self.assertNotIn('backend is being investigated', repr(self.source.search('DSM now')))
        self.source.collection_roots = (self.base,)
        result = self.source.search('DSM now')
        self.assertIn('backend is being investigated', repr(result))
        self.assertIn('Local work projects', result[0].title)
        event['payload']['item']['content'][0]['text'] = 'WEB billing current work is underway.'
        self.session([event], cwd=self.base)
        result = self.source.search('DSM now')
        self.assertEqual(len(result), 1)
        self.assertIn('WEB:', result[0].title)

    def test_current_context_survives_midnight_but_plain_today_dsm_does_not_replay_yesterday(self):
        self.now = datetime(2026, 10, 30, 0, 5, tzinfo=timezone.utc)
        event = {'type': 'event_msg', 'timestamp': '2026-10-29T23:59:00Z', 'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'phase': 'commentary', 'content': [{'type': 'Text', 'text': 'WEB MIDNIGHT_ONGOING_WORK_CANARY'}]}}}
        self.session([event])
        current = self.source.search('What are we currently working on?')
        self.assertIn('MIDNIGHT_ONGOING_WORK_CANARY', repr(current))
        self.assertIn('2026-10-29 23:59', current[0].text)
        self.assertIn('recently', current[0].title)
        daily = self.source.search('What is your DSM today?')
        self.assertNotIn('MIDNIGHT_ONGOING_WORK_CANARY', repr(daily))

    def test_requested_yesterday_iso_month_and_forced_history_phrase_use_actual_day(self):
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        self.session([self.final('WEB YESTERDAY_WORK_CANARY', '2026-10-29T12:00:00+08:00'),
                      self.final('WEB TODAY_WORK_CANARY', '2026-10-30T00:10:00+08:00')])
        for question in ('DSM updates yesterday', 'What did we work on October 29?', 'What did we work on 2026-10-29?'):
            with self.subTest(question=question):
                result = self.source.search(question)
                self.assertIn('YESTERDAY_WORK_CANARY', repr(result))
                self.assertNotIn('TODAY_WORK_CANARY', repr(result))
                self.assertEqual(self.source.status()['day'], '2026-10-29')
                self.assertIn('2026-10-29', result[0].title)
        result = self.source.search('Why cant you access Claude or Codex history?', day='2026-10-29', force=True)
        self.assertIn('YESTERDAY_WORK_CANARY', repr(result))
        self.assertNotIn('TODAY_WORK_CANARY', repr(result))
        today = self.source.search('Today DSM please')
        self.assertIn('TODAY_WORK_CANARY', repr(today))
        self.assertNotIn('YESTERDAY_WORK_CANARY', repr(today))

    def test_target_day_modified_files_precede_later_review_chatter_within_byte_budget(self):
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        primary = self.session([self.final('WEB TARGET_DAY_WORK_CANARY', '2026-10-29T12:00:00+08:00')], name='yesterday.jsonl')
        modified = datetime.fromisoformat('2026-10-29T13:00:00+08:00').timestamp()
        os.utime(primary, (modified, modified))
        for number in range(20):
            self.session([self.final('WEB NEW_DAY_CHATTER_CANARY', '2026-10-30T00:10:00+08:00')], name=f'newer-{number}.jsonl')
        with patch.object(work, 'MAX_BYTES', work.MAX_TAIL + 2 * work.MAX_LINE):
            result = self.source.search('DSM yesterday')
        self.assertIn('TARGET_DAY_WORK_CANARY', repr(result))
        self.assertNotIn('NEW_DAY_CHATTER_CANARY', repr(result))
        self.assertTrue(self.source.status()['bounded'])
        self.assertIn('not exhaustive for 2026-10-29', result[0].text)

    def test_forced_tool_owner_disable_wins_and_unavailable_is_dated(self):
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        unavailable = self.source.search('Why no history?', day='2026-10-29', force=True)
        self.assertEqual(unavailable[0].id, 'activity-unavailable-2026-10-29')
        self.assertIn('requested local day 2026-10-29', unavailable[0].text)
        self.source.config['reply_behavior'] = {'daily_activity': False}
        with patch.object(self.source, '_files', side_effect=AssertionError('disabled owner must never scan')):
            self.assertEqual(self.source.search('Any history wording', day='2026-10-29', force=True), [])
        self.assertEqual(self.source.status()['state'], 'disabled')

    def test_internal_review_sessions_do_not_starve_owner_or_other_provider(self):
        for number in range(40):
            path = self.session([self.final('WEB INTERNAL_REVIEW_CANARY')], name=f'review-{number}.jsonl')
            rows = path.read_text(encoding='utf-8').splitlines()
            meta = json.loads(rows[0])
            meta['payload']['source'] = {'subagent': {'thread_spawn': {'depth': 1}}}
            rows[0] = json.dumps(meta)
            path.write_text('\n'.join(rows) + '\n', encoding='utf-8')
            os.utime(path, (self.now.timestamp(), self.now.timestamp()))
        self.session([self.final('WEB OWNER_PARENT_WORK_CANARY')], name='parent.jsonl')
        claude = self.base / 'claude'
        claude.mkdir()
        row = {'type': 'assistant', 'cwd': str(self.project), 'timestamp': '2026-10-29T11:00:00Z', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'WEB CLAUDE_PARENT_WORK_CANARY'}]}}
        (claude / 'parent.jsonl').write_text(json.dumps(row)+'\n', encoding='utf-8')
        os.utime(claude / 'parent.jsonl', (self.now.timestamp(), self.now.timestamp()))
        nested = claude / 'subagents'
        nested.mkdir()
        (nested / 'worker.jsonl').write_text(json.dumps({**row, 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'WEB CLAUDE_CHILD_CANARY'}]}})+'\n', encoding='utf-8')
        self.source.roots['claude'] = claude
        result = repr(self.source.search('DSM'))
        self.assertIn('OWNER_PARENT_WORK_CANARY', result)
        self.assertIn('CLAUDE_PARENT_WORK_CANARY', result)
        self.assertNotIn('INTERNAL_REVIEW_CANARY', result)
        self.assertNotIn('CLAUDE_CHILD_CANARY', result)

    def test_readonly_index_and_historical_seek_find_old_parent_before_large_new_tail(self):
        import sqlite3
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        root = self.base / '.codex' / 'sessions'
        folder = root / '2026' / '10' / '05'
        folder.mkdir(parents=True)
        parent = folder / 'owner.jsonl'
        metadata = {'type': 'session_meta', 'payload': {'cwd': str(self.project), 'source': 'vscode'}}
        old = [self.final('WEB earlier work '+str(i)+' '+('x'*1000), '2026-10-28T12:00:00+08:00') for i in range(1400)]
        target = [self.final('WEB HISTORICAL_PARENT_WORK_CANARY '+str(i)+' '+('x'*1000), '2026-10-29T23:00:00+08:00') for i in range(300)]
        newer = [self.final('WEB NEXT_DAY_ONLY_CANARY '+str(i)+' '+('x'*1000), '2026-10-30T00:10:00+08:00') for i in range(900)]
        giant = {'type': 'response_item', 'timestamp': '2026-10-28T23:00:00+08:00', 'payload': {'type': 'function_call_output', 'output': 'x' * (2 * 1024 * 1024)}}
        parent.write_text('\n'.join(json.dumps(row) for row in [metadata, *old, giant, *target, *newer])+'\n', encoding='utf-8')
        os.utime(parent, (self.now.timestamp(), self.now.timestamp()))
        database = root.parent / 'state_5.sqlite'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE threads(rollout_path TEXT,updated_at INTEGER,source TEXT)')
            db.execute('INSERT INTO threads VALUES(?,?,?)', (str(parent), int(self.now.timestamp()), 'vscode'))
        original = database.read_bytes()
        self.source.roots = {'codex': root}
        result = self.source.search('DSM yesterday')
        self.assertIn('HISTORICAL_PARENT_WORK_CANARY', repr(result))
        self.assertNotIn('NEXT_DAY_ONLY_CANARY', repr(result))
        self.assertTrue(self.source.status()['bounded'])
        self.assertLessEqual(self.source.status()['bytes_scanned'], work.MAX_BYTES)
        self.assertEqual(database.read_bytes(), original)

    def test_claude_parent_collection_report_without_alias_is_visible_work(self):
        row = {'type': 'assistant', 'cwd': str(self.base), 'timestamp': '2026-10-29T11:00:00Z', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'Finished the local work-log cleanup and reviewed the release notes.'}]}}
        self.session([row], provider='claude', cwd=self.base)
        self.source.roots = {'claude': self.sessions}
        self.source.collection_roots = (self.base,)
        result = self.source.search('DSM')
        self.assertIn('work-log cleanup', repr(result))
        self.assertIn('Local work projects', result[0].title)

    def test_future_release_dates_do_not_interrupt_non_activity_jira_retrieval(self):
        engine = Knowledge(self.config)
        engine.activity.clock = lambda: self.now
        engine.atlassian = {'configured': True}
        ticket = Source('jira-ENG-123', 'Release plan', 'Ticket release planning evidence', 'https://example.atlassian.net/browse/ENG-123', 'jira')
        with patch.object(engine, '_credentials', return_value=('https://example.atlassian.net', {})), patch.object(engine, '_jira', return_value=[ticket]) as jira, patch.object(engine, '_confluence', return_value=[]), patch.object(engine, '_local', return_value=[]), patch.object(engine.datadog, 'search', return_value=[]):
            questions = ('Plan release 2026-11-01 for ENG-123',
                         'Check release 2026-02-30 in ENG-123',
                         'What updates are planned for ENG-123 on 2026-11-05?',
                         'What work is planned for release 2026-11-05?',
                         'Show tasks scheduled for 2026-11-05')
            for question in questions:
                result = engine.search(question)
                self.assertIn(ticket, result)
                self.assertEqual(engine.status()['activity']['state'], 'not_requested')
            self.assertEqual(jira.call_count, len(questions))
        with self.assertRaises(ValueError):
            self.source.search('DSM 2026-11-01')

    def test_past_ticket_date_does_not_fill_source_slots_with_unrelated_work_activity(self):
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        self.session([self.final('WEB UNRELATED_ACTIVITY_CANARY ' + str(i),
                                 '2026-10-29T12:00:00+08:00') for i in range(8)])
        engine = Knowledge(self.config)
        engine.activity = self.source
        engine.atlassian = {'configured': True}
        ticket = Source('jira-ENG-123', 'Requested ticket', 'Exact dated ticket updates',
                        'https://example.atlassian.net/browse/ENG-123', 'jira')
        local = [Source('local-' + str(i), 'Local note', 'Other matching work note', '', 'local')
                 for i in range(4)]
        with patch.object(engine, '_credentials', return_value=('https://example.atlassian.net', {})), patch.object(engine, '_jira', return_value=[ticket]) as jira, patch.object(engine, '_confluence', return_value=[]), patch.object(engine, '_local', return_value=local), patch.object(engine.datadog, 'search', return_value=[]):
            for question in ('What updates happened on ticket ENG-123 on 2026-10-29?',
                             'What work happened on ticket ENG-123 on October 29?'):
                result = engine.search(question)
                self.assertIn(ticket, result)
                self.assertNotIn('UNRELATED_ACTIVITY_CANARY', repr(result))
                self.assertEqual(engine.status()['activity']['state'], 'not_requested')
            self.assertEqual(jira.call_count, 2)
        self.assertIn('UNRELATED_ACTIVITY_CANARY', repr(self.source.search('What did we work on October 29?')))
        self.assertIn('UNRELATED_ACTIVITY_CANARY', repr(self.source.search(
            'What updates happened on ticket ENG-123?', day='2026-10-29', force=True)))

    def test_historical_claude_rows_with_timestamp_after_message_seek_before_new_day_tail(self):
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        claude = self.base / 'claude-history'
        claude.mkdir()
        parent = claude / 'parent.jsonl'
        metadata = {'type': 'user', 'cwd': str(self.project), 'message': {'role': 'user', 'content': 'PRIVATE_USER_PROMPT_CANARY'}}
        def row(text, at):
            return {'parentUuid': None, 'isSidechain': False, 'cwd': str(self.project), 'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': text+' '+('x'*1000)}]}, 'timestamp': at}
        rows = [row('WEB older work', '2026-10-28T12:00:00+08:00') for _ in range(200)]
        rows += [row('WEB CLAUDE_HISTORICAL_OWNER_CANARY', '2026-10-29T23:00:00+08:00') for _ in range(100)]
        rows += [row('WEB CLAUDE_NEW_DAY_CANARY', '2026-10-30T00:10:00+08:00') for _ in range(800)]
        parent.write_text('\n'.join(json.dumps(item) for item in [metadata, *rows])+'\n', encoding='utf-8')
        os.utime(parent, (self.now.timestamp(), self.now.timestamp()))
        self.source.roots = {'claude': claude}
        result = self.source.search('DSM yesterday')
        self.assertIn('CLAUDE_HISTORICAL_OWNER_CANARY', repr(result))
        self.assertNotIn('CLAUDE_NEW_DAY_CANARY', repr(result))
        self.assertNotIn('PRIVATE_USER_PROMPT_CANARY', repr(result))
        self.assertTrue(self.source.status()['bounded'])
        self.assertLessEqual(self.source.status()['bytes_scanned'], work.MAX_BYTES)

    def test_subagent_directory_is_pruned_before_discovery_budget(self):
        claude = self.base / 'claude-prune'
        owner = claude / 'owner-project'
        owner.mkdir(parents=True)
        row = {'type': 'assistant', 'cwd': str(self.project), 'timestamp': '2026-10-29T11:00:00Z', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'WEB OWNER_BEFORE_QA_BUDGET_CANARY'}]}}
        (owner / 'parent.jsonl').write_text(json.dumps(row)+'\n', encoding='utf-8')
        os.utime(owner / 'parent.jsonl', (self.now.timestamp(), self.now.timestamp()))
        noise = claude / 'noise-project' / 'subagents'
        noise.mkdir(parents=True)
        for number in range(100):
            (noise / f'worker-{number}.jsonl').write_text(json.dumps(row)+'\n', encoding='utf-8')
        self.source.roots = {'claude': claude}
        with patch.object(work, 'MAX_VISITED', 10):
            result = self.source.search('DSM')
        self.assertIn('OWNER_BEFORE_QA_BUDGET_CANARY', repr(result))
        self.assertEqual(self.source.status()['providers']['claude']['parents_scanned'], 1)

    def test_two_windows_recover_advanced_claude_final_and_keep_both_providers(self):
        self.now = datetime.fromisoformat('2026-10-30T00:30:00+08:00')
        self.session([self.final('WEB CODEX_OWNER_TOPIC_CANARY', '2026-10-29T23:00:00+08:00')])
        claude = self.base / 'claude-two-windows'
        claude.mkdir()
        rows = [
            {'type': 'user', 'cwd': str(self.project), 'message': {'role': 'user', 'content': 'PRIVATE_USER_PROMPT_CANARY'}},
            {'parentUuid': None, 'cwd': str(self.project), 'type': 'assistant', 'timestamp': '2026-10-29T23:58:00+08:00', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'WEB CLAUDE_OWNER_FINAL_CANARY'}]}},
            {'type': 'user', 'timestamp': '2026-10-30T00:01:00+08:00', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'RAW_TOOL_OUTPUT_CANARY '+('x'*300000)}]}},
            {'type': 'assistant', 'timestamp': '2026-10-30T00:02:00+08:00', 'message': {'role': 'assistant', 'stop_reason': 'tool_use', 'content': [{'type': 'thinking', 'thinking': 'PRIVATE_REASONING_CANARY'}]}},
        ]
        file = claude / 'parent.jsonl'
        file.write_text('\n'.join(json.dumps(row) for row in rows)+'\n', encoding='utf-8')
        os.utime(file, (self.now.timestamp(), self.now.timestamp()))
        self.source.roots['claude'] = claude
        # Observed giant-row non-convergence: first historical window still
        # lies at the advanced EOF. Exactly one preceding window must recover.
        with patch.object(self.source, '_historical_end', side_effect=lambda stream, size, before, deadline: size):
            for _ in range(3):
                result = self.source.search('DSM yesterday')
                self.assertIn('CODEX_OWNER_TOPIC_CANARY', repr(result))
                self.assertIn('CLAUDE_OWNER_FINAL_CANARY', repr(result))
                for value in ('PRIVATE_USER_PROMPT_CANARY', 'RAW_TOOL_OUTPUT_CANARY', 'PRIVATE_REASONING_CANARY'):
                    self.assertNotIn(value, repr(result))
                status = self.source.status()
                self.assertEqual(status['providers']['codex']['work_records'], 1)
                self.assertEqual(status['providers']['claude']['work_records'], 1)
                self.assertEqual(status['providers']['claude']['windows'], 2)
                self.assertTrue(all(count <= 2 for count in self.source._window_counts.values()))
                self.assertTrue(all(count <= work.MAX_OVERHEAD for count in self.source._parent_overhead.values()))
                self.assertLessEqual(status['bytes_scanned'], work.MAX_BYTES)

    def test_far_valid_target_anchor_survives_unconverged_giant_row_bounds(self):
        before = datetime.fromisoformat('2026-10-30T00:00:00+08:00')
        class SparseLog:
            def __init__(reader):
                reader.calls = 0
            def seek(reader, _position):
                pass
            def read(reader, amount):
                reader.calls += 1
                if reader.calls <= 2:
                    stamp = '2026-10-29T23:00:00+08:00' if reader.calls == 1 else '2026-10-30T00:01:00+08:00'
                    row = b'\n' + json.dumps({'timestamp': stamp, 'type': 'event_msg'}).encode() + b'\n'
                    return row + b'x' * (amount - len(row))
                return b'x' * amount
        self.source._bytes = 0
        end = self.source._historical_end(SparseLog(), 10 * 1024 * 1024, before, work.time.monotonic() + 2)
        anchor = 5 * 1024 * 1024 - 4096 + 1
        self.assertEqual(end, anchor + work.MAX_TAIL - 1)
        self.assertLessEqual(self.source._bytes, work.MAX_OVERHEAD)
        self.assertTrue(self.source._partial)

    def test_provider_without_genuine_record_is_partial_not_combined_coverage(self):
        self.session([self.final('WEB OWNER_WORK_CANARY')])
        claude = self.base / 'claude-no-record'
        claude.mkdir()
        row = {'type': 'user', 'cwd': str(self.project), 'timestamp': '2026-10-29T11:00:00Z', 'message': {'role': 'user', 'content': 'PRIVATE_PROMPT_ONLY_CANARY'}}
        file = claude / 'parent.jsonl'
        file.write_text(json.dumps(row)+'\n', encoding='utf-8')
        os.utime(file, (self.now.timestamp(), self.now.timestamp()))
        self.source.roots['claude'] = claude
        result = self.source.search('DSM')
        providers = self.source.status()['providers']
        self.assertEqual(providers['codex']['work_records'], 1)
        self.assertEqual(providers['claude']['work_records'], 0)
        self.assertEqual(providers['claude']['returned_records'], 0)
        self.assertEqual(providers['claude']['state'], 'partial')
        self.assertGreater(providers['claude']['parents_scanned'], 0)
        self.assertNotIn('PRIVATE_PROMPT_ONLY_CANARY', repr(result))
        providers['claude']['work_records'] = 10
        self.assertEqual(self.source.status()['providers']['claude']['work_records'], 0)

    def test_replaced_session_during_open_is_rejected(self):
        path = self.session([self.final('WEB REPLACEMENT_CANARY')])
        real_open = work.os.open
        def replace(file, flags):
            fd = real_open(file, flags)
            Path(file).unlink()
            Path(file).write_text('replacement', encoding='utf-8')
            return fd
        with patch.object(work.os, 'open', side_effect=replace):
            self.assertNotIn('REPLACEMENT_CANARY', repr(self.source.search('DSM')))


if __name__ == '__main__':
    unittest.main()
