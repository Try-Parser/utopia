"""Sprint history evidence and one-ticket sprint changes through the owner's Jira account (fake HTTP)."""
import json
from pathlib import Path
import sys
import unittest
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.atlassian_actions import AtlassianActionError, Requester, receipt_fields, receipt_supports
from teams_assistant.capabilities import tools_for, DEFAULT_TOOLS
from teams_assistant.investigation import Investigation
from teams_assistant.jira_actions import MAX_SPRINT_CHANGES_PER_MESSAGE, JiraIssueActions, adf_text
from test_teams_assistant_jira_actions import BASE, FakeJira, JiraFixture

SAM_FIRST = 'How did ENG-1036 end up in Sprint 9 again? It already shipped back in Sprint 4.'
SAM_SECOND = 'ok sige, please take it out of the current sprint.'
SPRINT_14 = {'id': 914, 'name': 'Sprint 4', 'state': 'closed', 'startDate': '2026-07-06T00:00:00Z', 'endDate': '2026-07-17T00:00:00Z',
             'completeDate': '2026-07-17T09:00:00Z'}
SPRINT_21 = {'id': 921, 'name': 'Sprint 9', 'state': 'active', 'startDate': '2026-10-26T00:00:00Z', 'endDate': '2026-11-06T00:00:00Z'}


class FakeAgileJira(FakeJira):
    def __init__(self):
        super().__init__()
        self.issues['ENG-1036'] = {'summary': 'Queue fairness', 'status': {'name': 'Acceptance'},
                                    'fixVersions': [{'name': 'v4.2.0', 'released': True, 'releaseDate': '2026-07-20'}],
                                    'customfield_10038': [SPRINT_14, SPRINT_21]}
        self.changelog = [
            {'created': '2026-07-20T10:00:00.000+0800', 'author': {'displayName': 'Alex Rivera', 'emailAddress': 'hidden@fixture'},
             'items': [{'field': 'Fix Version', 'fromString': None, 'toString': 'v4.2.0'}]},
            {'created': '2026-10-27T09:12:00.000+0800', 'author': {'displayName': 'Jordan Lee'},
             'items': [{'field': 'Sprint', 'fromString': 'Sprint 4', 'toString': 'Sprint 4, Sprint 9'},
                       {'field': 'description', 'fromString': 'private', 'toString': 'private'}]}]
        self.sprints = {921: SPRINT_21, 922: {'id': 922, 'name': 'Sprint 22', 'state': 'future'}, 914: SPRINT_14}

    def get(self, url, headers, max_bytes):
        parts = urllib.parse.urlsplit(url)
        if parts.path.endswith('/changelog'):
            return {'values': self.changelog, 'isLast': True}
        if parts.path.startswith('/rest/agile/1.0/sprint/'):
            return self.sprints[int(parts.path.rsplit('/', 1)[-1])]
        return super().get(url, headers, max_bytes)

    def write(self, method, url, headers, payload, max_bytes):
        path = urllib.parse.urlsplit(url).path
        if path == '/rest/agile/1.0/backlog/issue' or path.startswith('/rest/agile/1.0/sprint/'):
            self.writes.append((method, path, payload))
            for key in payload['issues']:
                kept = [item for item in self.issues[key]['customfield_10038'] if item['state'] == 'closed']
                if path.startswith('/rest/agile/1.0/sprint/'):
                    kept.append(self.sprints[int(path.split('/')[5])])
                self.issues[key]['customfield_10038'] = kept
            return 204, {}
        return super().write(method, url, headers, payload, max_bytes)


class SprintFixture(JiraFixture):
    def setUp(self):
        super().setUp()
        self.remote = FakeAgileJira()

    def broker(self, question, history=(), request_id='message-sprint'):
        knowledge = self.knowledge()
        knowledge.action_state = Path(self.private.name) / request_id
        knowledge.atlassian_writer = self.remote.write
        knowledge.bind_requester(request_id, 'Sam Patel', 'https://teams.microsoft.com/l/message/c/1')
        broker = Investigation(knowledge)
        broker.bind_request(question, request_id, history=history)
        return broker


class HistoryTests(SprintFixture):
    def test_history_shows_sprints_fix_versions_and_who_added_the_sprint_when(self):
        source = self.actions().issue_history('eng-1036')
        self.assertEqual((source.origin, source.url), ('jira', BASE + '/browse/ENG-1036'))
        for expected in ('Sprint 4 [closed, 2026-07-06 to 2026-07-17', 'Sprint 9 [active', 'v4.2.0 (released 2026-07-20)',
                         '2026-10-27T09:12:00 Jordan Lee: Sprint "Sprint 4" -> "Sprint 4, Sprint 9"',
                         'Alex Rivera: Fix Version "-" -> "v4.2.0"'):
            self.assertIn(expected, source.text)
        self.assertNotIn('private', source.text)
        self.assertNotIn('hidden@fixture', source.text)
        with self.assertRaisesRegex(AtlassianActionError, 'allowed project'):
            self.actions().issue_history('HR-1')


class SprintChangeTests(SprintFixture):
    def test_remove_from_the_open_sprint_uses_the_agile_backlog_endpoint_with_attribution(self):
        receipt = self.actions().change_sprint('ENG-1036', 'remove_from_sprint')
        method, path, payload = self.writes('POST')[0]
        self.assertEqual((method, path, payload), ('POST', '/rest/agile/1.0/backlog/issue', {'issues': ['ENG-1036']}))
        comment = self.writes('POST')[1]
        self.assertEqual(comment[1], '/rest/api/3/issue/ENG-1036/comment')
        self.assertIn('Removed from Sprint 9 (back to the backlog).', adf_text(comment[2]['body']))
        self.assertTrue(adf_text(comment[2]['body']).startswith('Requested by Sam Patel via Teams'))
        fields = receipt_fields(receipt)
        self.assertEqual((fields['kind'], fields['target'], fields['verified']), ('jira_sprint', 'ENG-1036', 'sprint_verified'))
        with self.assertRaisesRegex(AtlassianActionError, 'not in an open sprint'):
            self.actions().change_sprint('ENG-1036', 'remove_from_sprint')

    def test_move_only_into_open_sprints_and_never_in_bulk(self):
        self.remote.issues['ENG-7']['customfield_10038'] = []
        self.actions().change_sprint('ENG-7', 'move_to_sprint', 922)
        self.assertEqual(self.writes('POST')[0][:2], ('POST', '/rest/agile/1.0/sprint/922/issue'))
        for sprint, message in ((914, 'closed'), (None, 'needs the sprint_id'), ('922', 'needs the sprint_id')):
            with self.subTest(sprint=sprint), self.assertRaisesRegex(AtlassianActionError, message):
                self.actions().change_sprint('ENG-7', 'move_to_sprint', sprint)
        with self.assertRaisesRegex(AtlassianActionError, 'remove_from_sprint or move_to_sprint'):
            self.actions().change_sprint('ENG-7', 'delete_sprint')
        for index in range(MAX_SPRINT_CHANGES_PER_MESSAGE - 1):
            self.remote.issues['ENG-7']['customfield_10038'] = [SPRINT_21]
            self.actions().change_sprint('ENG-7', 'remove_from_sprint')
        self.remote.issues['ENG-7']['customfield_10038'] = [SPRINT_21]
        with self.assertRaisesRegex(AtlassianActionError, 'never in bulk'):
            self.actions().change_sprint('ENG-7', 'remove_from_sprint')

    def test_claims_need_a_jira_sprint_receipt_for_that_key(self):
        self.actions().change_sprint('ENG-1036', 'remove_from_sprint')
        receipts = self.session.receipts
        self.assertTrue(receipt_supports('removed', 'ENG-1036 from Sprint 9', receipts))
        self.assertTrue(receipt_supports('moved', 'ENG-1036 to the backlog', receipts))
        self.assertFalse(receipt_supports('removed', 'ENG-7 from the sprint', receipts))
        self.assertFalse(receipt_supports('moved', 'ENG-1036 to In Review', receipts))


class GrantAndBindingTests(SprintFixture):
    def test_sprint_tools_follow_owner_switch_and_connector_availability(self):
        config = {'atlassian': {'projects': ['ENG']}}
        self.assertLessEqual({'read_jira_issue_history', 'move_jira_issue_sprint'}, set(tools_for(config)))
        disabled = tools_for({**config, 'reply_behavior': {'jira_issue_writes': False}})
        self.assertNotIn('move_jira_issue_sprint', disabled)
        self.assertIn('read_jira_issue_history', disabled)
        self.assertNotIn('read_jira_issue_history', tools_for({}))

    def test_sams_follow_up_binds_the_ticket_from_his_earlier_turn_only(self):
        history = [{'role': 'user', 'content': SAM_FIRST}, {'role': 'assistant', 'content': 'ENG-99 was also in Sprint 9.'}]
        broker = self.broker(SAM_SECOND, history)
        tools = {item['name'] for item in broker._request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']}
        self.assertLessEqual({'read_jira_issue_history', 'move_jira_issue_sprint'}, tools)
        read = json.loads(broker._call('read_jira_issue_history', {'issue_key': 'ENG-1036'})['content'][0]['text'])
        self.assertIn('Jordan Lee', read['sources'][0]['text'])
        # The full conversation is supplied to the brain; the broker does not keyword-route targets.
        moved = json.loads(broker._call('move_jira_issue_sprint', {'issue_key': 'ENG-1036', 'action': 'remove_from_sprint'})
                           ['content'][0]['text'])
        self.assertEqual(receipt_fields(broker.action_session.receipts[0])['kind'], 'jira_sprint')
        self.assertNotIn('alarm', moved)


if __name__ == '__main__':
    unittest.main()
