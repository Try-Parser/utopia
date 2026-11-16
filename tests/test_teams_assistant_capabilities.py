"""Owner capabilities control actual broker calls, not just prompt wording."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.capabilities import ALL_TOOLS, DEFAULT_TOOLS, LOCAL_ACTION_TOOLS, tools_for
from teams_assistant.investigation import Investigation
from teams_assistant.knowledge import Knowledge, Source
pass  # retired names: workplace_context_request


class CapabilitiesTests(unittest.TestCase):
    def broker(self, **preferences):
        knowledge = Knowledge({'reply_behavior': {'confluence_edits': False, 'jira_comment_writes': False, 'jira_issue_writes': False, 'pr_reviews': False, **preferences}})
        knowledge.activity.roots = {}
        return Investigation(knowledge)

    def test_owner_preferences_control_tools_without_per_message_keyword_grants(self):
        off = {'confluence_edits': False, 'jira_comment_writes': False, 'jira_issue_writes': False, 'pr_reviews': False}
        self.assertEqual(tools_for({'reply_behavior': off}), DEFAULT_TOOLS)
        self.assertNotIn('edit_work_file', tools_for({}))
        self.assertNotIn('run_project_checks', tools_for({}))
        allowed = {'reply_behavior': {**off, 'code_edits': True, 'project_checks': True}}
        self.assertEqual(tools_for(allowed), DEFAULT_TOOLS + LOCAL_ACTION_TOOLS)
        disabled = tools_for({'reply_behavior': {'web_research': False}})
        self.assertNotIn('search_web', disabled)
        self.assertNotIn('read_web_page', disabled)
        with self.assertRaises(ValueError):
            tools_for({'reply_behavior': {'code_edits': 'yes'}})

    def test_advertised_tools_and_annotations_match_actual_permissions(self):
        broker = self.broker()
        result = broker._request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        tools = {item['name']: item for item in result['result']['tools']}
        self.assertEqual(tuple(tools), DEFAULT_TOOLS)
        self.assertTrue(tools['search_web']['annotations']['readOnlyHint'])
        self.assertTrue(tools['search_web']['annotations']['openWorldHint'])
        for name in ('edit_work_file', 'run_project_checks'):
            with self.assertRaises(ValueError):
                broker._call(name, {'workspace_id': 'fabricated'})
        with tempfile.TemporaryDirectory() as private:
            actions = self.broker(code_edits=True, project_checks=True)
            actions.knowledge.action_state = Path(private)
            actions.bind_request('Edit this file and run the tests', 'fixture-message')
            action_tools = actions._request({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})['result']['tools']
        self.assertFalse(next(item for item in action_tools if item['name'] == 'edit_work_file')['annotations']['readOnlyHint'])

    def test_public_search_and_page_register_real_sources_and_report_availability(self):
        broker = self.broker()
        search = Source('web-result', 'Docs', 'Snippet only.', 'https://example.com/docs', 'web')
        page = Source('web-page-result', 'Docs page', 'Actual fetched text.', 'https://example.com/docs', 'web')
        with patch('teams_assistant.web_research.PublicWeb') as public:
            public.return_value.search.return_value = [search]
            public.return_value.read.return_value = [page]
            public.return_value.status.return_value = {'state': 'available'}
            result = broker._call('search_web', {'query': 'public library documentation'})
            payload = json.loads(result['content'][0]['text'])
            self.assertEqual(payload['sources'][0]['id'], search.id)
            self.assertEqual(payload['availability']['web']['state'], 'available')
            broker._call('read_web_page', {'url': page.url})
            self.assertEqual([source.id for source in broker.sources], [search.id, page.id])
            public.return_value.search.assert_called_once_with('public library documentation')
        with patch('teams_assistant.web_research.PublicWeb') as public:
            with self.assertRaises(ValueError):
                self.broker(web_research=False)._call('search_web', {'query': 'public docs'})
            public.assert_not_called()

    def test_read_work_file_exposes_hash_for_conflict_checked_edits(self):
        import hashlib
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'sample.py'
            path.write_text('answer = 42\n')
            broker = self.broker(work_folders=[temp])
            broker._workspaces = {'sample': {'root': Path(temp), 'name': 'Sample'}}
            source = broker._read('sample', 'sample.py')
            self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), source.text)
            self.assertNotIn(temp, source.text)

    def test_actions_need_a_durable_coordinator_identity_even_when_owner_enables_them(self):
        broker = self.broker(code_edits=True, project_checks=True)
        broker.bind_request('please edit the file', None)
        self.assertNotIn('edit_work_file', broker.tool_names)
        self.assertNotIn('run_project_checks', broker.tool_names)
        with self.assertRaises(ValueError):
            broker._call('edit_work_file', {'workspace_id': 'fabricated'})

    def test_broker_preserves_edit_receipt_and_withholds_replay_after_restart(self):
        import hashlib
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / 'project'
            private = Path(temporary) / 'private'
            project.mkdir()
            target = project / 'sample.py'
            target.write_text('VALUE = 1\n')
            def prepared():
                broker = self.broker(code_edits=True, work_folders=[str(project)])
                broker.knowledge.action_state = private
                broker._workspaces = {'sample': {'root': project, 'name': 'Sample'}}
                broker.bind_request('Edit this file', 'durable-fixture-message')
                return broker
            first = prepared()
            reply = first._call('edit_work_file', {'workspace_id': 'sample', 'path': 'sample.py',
                'expected_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                'old_text': 'VALUE = 1', 'new_text': 'VALUE = 2'})
            source_id = json.loads(reply['content'][0]['text'])['sources'][0]['id']
            self.assertEqual(target.read_text(), 'VALUE = 2\n')
            restarted = prepared()
            self.assertNotIn('edit_work_file', restarted.tool_names)
            self.assertIn(source_id, [source.id for source in restarted.sources])
            with self.assertRaises(ValueError):
                restarted._call('edit_work_file', {'workspace_id': 'sample', 'path': 'sample.py',
                    'expected_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                    'old_text': 'VALUE = 2', 'new_text': 'VALUE = 3'})
            self.assertEqual(target.read_text(), 'VALUE = 2\n')

    def test_jira_comments_owner_switch_prevents_comment_network_requests(self):
        knowledge = Knowledge({'atlassian': {'projects': ['ENG'], 'spaces': []},
                               'reply_behavior': {'jira_comments': False}})
        issue = {'key': 'ENG-123', 'fields': {'project': {'key': 'ENG'}, 'summary': 'Fixture',
                 'description': 'Requirements', 'status': {'name': 'In QA'}}}
        with patch.object(knowledge, '_credentials', return_value=('https://example.atlassian.net', {})), \
                patch.object(knowledge, '_request', return_value=issue) as request:
            sources = knowledge.search_connected('https://example.atlassian.net/browse/ENG-123?focusedCommentId=456')
        self.assertTrue(sources)
        self.assertEqual(request.call_count, 1)
        self.assertNotIn('/comment/', request.call_args.args[1])
        self.assertEqual(knowledge.status()['jira']['comments'][0]['state'], 'disabled')
        self.assertTrue(knowledge.status()['jira']['partial'])


if __name__ == '__main__':
    unittest.main()
