"""Ticket-centric owner work history: fixture transcripts, memory, a real local git repo and a fake Jira."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import knowledge as knowledge_module, work_activity
from teams_assistant.knowledge import Knowledge, _rank_ticket_history
pass  # retired names: activity_grounded, owner_activity_present

KEY = 'ENG-1204'
OWNER_REPORT = ('Shipped the save-check fix for ENG-1204: web-api PR #58 merged to release-candidate and released to stage1 on '
                '2026-10-30 (stage1-web-api build #41). Remaining: QA retest of the checkout step.')


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=Owner Person', '-c', 'user.email=owner@example.invalid', *args],  # ai-department-allow: email (fixture)
                          cwd=str(cwd), check=True, capture_output=True, text=True).stdout


def write_jsonl(path, rows, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
    os.utime(path, (mtime, mtime))


class TicketWorkHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / 'home'
        now = time.time()
        self.old = now - 4 * 86400
        # Claude session: the request names the key; the final report (anonymized from the live 10-30 work) follows.
        write_jsonl(self.home / '.claude' / 'projects' / 'c--work' / 'session-a.jsonl', [
            {'type': 'user', 'cwd': 'D:/work/product-service', 'timestamp': '2026-10-30T10:00:00Z',
             'message': {'role': 'user', 'content': 'Please finish ' + KEY + ' save-check.'}},
            {'type': 'assistant', 'timestamp': '2026-10-30T11:00:00Z',
             'message': {'role': 'assistant', 'stop_reason': 'tool_use', 'content': [{'type': 'tool_use', 'id': 't', 'name': 'Bash', 'input': {}}]}},
            {'type': 'assistant', 'timestamp': '2026-10-30T11:30:00Z',
             'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': OWNER_REPORT}]}}], self.old)
        # Codex session (event_msg AgentMessage final_answer shape), mentions the key only in the request.
        write_jsonl(self.home / '.codex' / 'sessions' / '2026' / '10' / '29' / 'rollout-b.jsonl', [
            {'type': 'session_meta', 'timestamp': '2026-10-29T09:00:00Z', 'payload': {'cwd': 'D:/work/web-api'}},
            {'type': 'response_item', 'timestamp': '2026-10-29T09:01:00Z', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': KEY + ' interview speed'}]}},
            {'type': 'event_msg', 'timestamp': '2026-10-29T12:00:00Z', 'payload': {'type': 'item_completed', 'item': {
                'type': 'AgentMessage', 'phase': 'final_answer', 'content': [{'type': 'Text', 'text': 'Interview fast path landed; tests 412 passed.'}]}}}],
            self.old - 86400)
        # An unrelated session never becomes evidence.
        write_jsonl(self.home / '.claude' / 'projects' / 'c--work' / 'session-c.jsonl', [
            {'type': 'assistant', 'timestamp': '2026-10-31T11:30:00Z',
             'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'Unrelated ENG-1 work.'}]}}], self.old)
        self.repo = Path(self.temp.name) / 'web-api'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'release-candidate')
        (self.repo / 'a.txt').write_text('a', encoding='utf-8')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-q', '-m', KEY + ' copilot: persist save truth')
        git(self.repo, 'branch', KEY + '-save-check')
        subprocess.run(['git', '-c', 'user.name=Other Dev', '-c', 'user.email=other@example.invalid', 'commit', '-q', '--allow-empty', '-m', KEY + ' review fixup'],  # ai-department-allow: email (fixture)
                       cwd=str(self.repo), check=True, capture_output=True)

    def history(self, **options):
        (self.home / 'memory.md').write_text('saved note', encoding='utf-8')
        memory = lambda keys: [{'name': 'case-mgmt-split', 'path': str(self.home / 'memory.md'),
                                'body': 'save-check #58 RELEASED stage1 2026-10-30 for ' + KEY + '; ENG-1204 in QA.'}]
        with patch.object(work_activity, '_owner_identities', return_value={'owner person', 'owner'}):
            return work_activity.ticket_work_history([KEY], repositories=[str(self.repo)], home=self.home, memory=memory, **options)

    def test_owner_sessions_memory_and_commits_across_time_are_activity_evidence(self):
        sources, status = self.history()
        titles = [source.title for source in sources]
        self.assertTrue(any(title == KEY + ' Claude session: reported work 2026-10-30' for title in titles))
        self.assertTrue(any(title == KEY + ' Codex session: reported work 2026-10-29' for title in titles))
        self.assertTrue(any(' saved memory ' in title and ': reported work ' in title for title in titles))
        import re
        gate = re.compile(r': (?:visible work update|reported work) (?:today|recently|\d{4}-\d{2}-\d{2})$')
        self.assertTrue(all(gate.search(source.title) for source in sources if source.origin == 'activity' and ' saved memory ' not in source.title))
        claude = next(source for source in sources if 'Claude session' in source.title)
        self.assertEqual(claude.origin, 'activity')
        self.assertTrue(claude.id.startswith('activity-'))
        self.assertIn('web-api PR #58 merged', claude.text)
        self.assertIn('product-service', claude.text)
        commits = {source.origin: source for source in sources if 'commits in web-api' in source.title}
        self.assertTrue(commits['activity'].title.startswith(KEY + ' commits in web-api: reported work '))
        self.assertIn('persist save truth', commits['activity'].text)
        self.assertIn('review fixup', commits['local'].text)
        self.assertNotIn('persist save truth', commits['local'].text)
        self.assertTrue(any(source.id.startswith('local-branches-') and KEY + '-save-check' in source.text for source in sources))
        self.assertFalse(any('Unrelated ENG-1' in source.text for source in sources))
        self.assertEqual((status['sessions'], status['memory_notes']), (2, 1))

    def test_window_and_bounds(self):
        sources, status = self.history(days=1)
        self.assertFalse(any(' session: ' in source.title for source in sources))
        self.assertEqual(work_activity.ticket_work_history(['not-a-key'], home=self.home)[0], [])
        self.assertEqual(work_activity.ticket_work_history([], home=self.home)[1]['keys'], [])

class FakeJira:
    def __init__(self):
        self.calls = []

    def __call__(self, url, headers, max_bytes):
        path = url.split('atlassian.net', 1)[1].split('?', 1)[0]
        self.calls.append(path)
        if path == '/rest/api/3/myself':
            return {'displayName': 'Owner Person'}
        if path == '/rest/api/3/field':
            return [{'id': 'customfield_20001', 'name': 'Team Developers'}, {'id': 'summary', 'name': 'Summary'}]
        if path == '/rest/api/3/issue/' + KEY:
            return {'id': '901', 'key': KEY, 'fields': {
                'summary': 'Copilot: split case management', 'status': {'name': 'In QA'}, 'assignee': {'displayName': 'QA Person'},
                'customfield_20001': [{'displayName': 'Owner Person'}], 'updated': '2026-11-02T10:00:00.000+0800',
                'customfield_10033': {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': [{'type': 'text', 'text': 'web-api #58'}]}]}}}
        if path == '/rest/api/3/issue/' + KEY + '/comment':
            return {'startAt': 0, 'maxResults': 10, 'total': 1, 'comments': [{'id': '7001', 'author': {'displayName': 'QA Person'},
                    'created': '2026-11-02T09:00:00.000+0800', 'body': {'type': 'doc', 'version': 1, 'content': [
                        {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'Retest: the location stage still repeats once.'}]}]}}]}
        if path == '/rest/api/3/issue/' + KEY + '/comment/7001':
            return {'id': '7001', 'author': {'displayName': 'QA Person'}, 'created': '2026-11-02T09:00:00.000+0800',
                    'body': {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': [
                        {'type': 'text', 'text': 'Retest on stage1: the location stage still repeats once.'}]}]}}
        if path == '/rest/dev-status/latest/issue/detail':
            return {'detail': [{'pullRequests': [
                {'id': '#58', 'name': KEY + ' save-check', 'status': 'MERGED', 'author': {'name': 'Owner Person'}, 'repositoryName': 'example-org/web-api',
                 'url': 'https://bitbucket.org/example-org/web-api/pull-requests/58', 'lastUpdate': '2026-10-30T03:00:00.000+0000',
                 'source': {'branch': KEY + '-save-check'}, 'destination': {'branch': 'release-candidate'}},
                {'id': '#351', 'name': 'follow-up', 'status': 'OPEN', 'author': {'name': 'Other Dev'}, 'repositoryName': 'example-org/web-api',
                 'url': 'https://evil.example/pr/351', 'lastUpdate': '2026-11-01', 'source': {'branch': 'x'}, 'destination': {'branch': 'y'}}]}]}
        raise ValueError('unexpected ' + path)


class KnowledgeTicketHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = Path(self.temp.name) / 'atlassian.env'
        env.write_text('ATLASSIAN_SITE=https://example.atlassian.net\nATLASSIAN_EMAIL=bot@example.invalid\nATLASSIAN_TOKEN=fixture-token\n', encoding='utf-8')  # ai-department-allow: email (fixture)
        self.jira = FakeJira()
        self.knowledge = Knowledge({'atlassian': {'env_file': str(env), 'projects': ['ENG']}}, transport=self.jira)

    def test_keys_come_from_the_question_then_recent_user_turns(self):
        self.assertEqual(self.knowledge.ticket_keys('have you looked at this? https://example.atlassian.net/browse/ENG-1204?focusedCommentId=1'), [KEY])
        history = [{'role': 'user', 'content': 'about ENG-1187'}, {'role': 'assistant', 'content': 'ENG-1 noted'}]
        self.assertEqual(self.knowledge.ticket_keys('and this one, done?', history), ['ENG-1187'])
        self.assertEqual(self.knowledge.ticket_keys('OTHER-5 status?'), [])

    def test_jira_fields_qa_comments_and_owner_prs_are_separated(self):
        with patch.object(work_activity, 'ticket_work_history', return_value=([], {'sessions': 0})):
            sources = self.knowledge.ticket_history('did you work on ENG-1204?')
        by_id = {source.id: source for source in sources}
        fields = by_id['jira-ticket-' + KEY]
        self.assertEqual(fields.origin, 'jira')
        for text in ('status In QA', 'assignee QA Person', 'developers Owner Person', 'RC-Ready PRs: web-api #58'):
            self.assertIn(text, fields.text)
        comments = by_id['jira-comments-' + KEY]
        self.assertIn('QA reports', comments.title)
        self.assertIn('location stage still repeats', comments.text)
        owner_pr = next(source for source in sources if 'pull request example-org/web-api #58' in source.title)
        self.assertEqual(owner_pr.title, KEY + ' pull request example-org/web-api #58 (merged): reported work 2026-10-30')
        self.assertEqual(owner_pr.origin, 'activity')
        self.assertIn('Owner pull request example-org/web-api #58', owner_pr.text)
        self.assertIn('State merged', owner_pr.text)
        self.assertEqual(owner_pr.url, 'https://bitbucket.org/example-org/web-api/pull-requests/58')
        other = next(source for source in sources if '#351' in source.title)
        self.assertEqual((other.origin, other.url), ('jira', ''))  # Foreign URL dropped; another author's PR is not owner work.
        self.assertEqual(sources[0].id, owner_pr.id)  # Owner PRs rank first.

    def test_the_linked_comment_is_fetched_and_ranked_first(self):
        with patch.object(work_activity, 'ticket_work_history', return_value=([], {'sessions': 0})):
            sources = self.knowledge.ticket_history('have you looked at this? https://example.atlassian.net/browse/ENG-1204?focusedCommentId=7001')
        self.assertEqual(sources[0].id, 'jira-comment-' + KEY + '-7001')
        self.assertIn('linked comment 7001', sources[0].title)
        self.assertIn('location stage still repeats once', sources[0].text)
        self.assertEqual(sources[0].origin, 'jira')  # QA's report, never the owner's work.

    def test_ranking_keeps_three_oldest_session_reports_per_key(self):
        from teams_assistant.knowledge import Source
        sessions = [Source('activity-' + str(day), f'{KEY} Claude session: reported work 2026-10-{day:02d}', 'x', '', 'activity') for day in range(20, 26)]
        ranked = _rank_ticket_history(sessions, [KEY])
        self.assertEqual([source.title[-2:] for source in ranked], ['20', '21', '22'])


if __name__ == '__main__':
    unittest.main()
