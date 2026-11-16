"""Owner-account Jira issue writes: additive updates, Waiting-for-QA stop, proven non-duplicate creation."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.action_state import ActionSession
from teams_assistant.atlassian_actions import AtlassianActionError, Requester, receipt_fields, receipt_supports
from teams_assistant.capabilities import tools_for, DEFAULT_TOOLS
from teams_assistant.investigation import Investigation
from teams_assistant.jira_actions import JiraIssueActions, adf_text
from teams_assistant.knowledge import Knowledge, Source
from teams_assistant import policies

BASE = 'https://example.atlassian.net'
OWNER = '557058:owner-account'
SAM = '557058:sam-account'
ATTRIBUTION = 'Requested by Sam Patel via Teams (https://teams.microsoft.com/l/message/c/1)'


def doc(text):
    return {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': [{'type': 'text', 'text': text}]}]}


class FakeJira:
    """In-memory Jira REST v3; records every write and never touches the network."""
    def __init__(self):
        self.issues = {'ENG-7': {'summary': 'Copilot retry', 'description': doc('Original description.'), 'labels': ['copilot'],
                                 'components': [{'id': '13093', 'name': 'WEB-API'}], 'priority': {'id': '3', 'name': 'Moderate'},
                                 'status': {'name': 'In Dev'}, 'assignee': {'accountId': SAM},
                                 'customfield_10031': None, 'customfield_10035': None, 'customfield_10034': None}}
        self.editmeta = {name: {'name': name} for name in ('summary', 'description', 'labels', 'customfield_10031',
                                                            'customfield_10035', 'customfield_10034', 'assignee')}
        self.editmeta['components'] = {'allowedValues': [{'id': '13093', 'name': 'WEB-API'}, {'id': '13102', 'name': 'web-app'}]}
        self.editmeta['priority'] = {'allowedValues': [{'id': '2', 'name': 'Critical'}, {'id': '3', 'name': 'Moderate'}]}
        self.transitions = [
            {'id': '881', 'name': 'Request review', 'to': {'name': 'For Review', 'statusCategory': {'key': 'indeterminate'}}},
            {'id': '521', 'name': 'On Hold', 'to': {'name': 'On Hold', 'statusCategory': {'key': 'indeterminate'}}},
            {'id': '2', 'name': 'Start Testing', 'to': {'name': 'In QA', 'statusCategory': {'key': 'indeterminate'}}},
            {'id': '511', 'name': 'Close', 'to': {'name': 'Closed', 'statusCategory': {'key': 'done'}}},
            {'id': '999', 'name': 'Needs fields', 'to': {'name': 'Developer Assessment', 'statusCategory': {'key': 'new'}},
             'fields': {'customfield_10039': {'name': 'Assessors', 'required': True, 'hasDefaultValue': False}}}]
        self.search = []
        self.writes = []
        self.transition_status = 204
        self.auto_assign_owner = False
        self.ignored_create_fields = set()
        self.ignored_update_fields = set()
        self.reverted_fields = {}
        self.failed_readback = False
        self.failed_update = False
        self.users = [{'accountId': SAM, 'displayName': 'Sam Patel'}, {'accountId': OWNER, 'displayName': 'Alex Rivera'}]
        self.create_fields = [{'fieldId': 'summary', 'required': True}, {'fieldId': 'customfield_10034', 'name': 'Team', 'required': False},
                              {'fieldId': 'labels', 'name': 'Labels', 'required': False},
                              {'fieldId': 'customfield_10035', 'name': 'Story Points', 'required': False}]

    def get(self, url, headers, max_bytes):
        assert headers['Authorization'] == 'Basic fixture'
        parts = urllib.parse.urlsplit(url)
        path, query = parts.path, urllib.parse.parse_qs(parts.query)
        if path == '/rest/api/3/myself':
            return {'accountId': OWNER, 'displayName': 'Alex Rivera'}
        if path == '/rest/api/3/user':
            found = [user for user in self.users if user['accountId'] == query['accountId'][0]]
            if not found:
                raise ValueError('unknown user')
            return found[0]
        if path == '/rest/api/3/user/picker':
            wanted = query['query'][0].casefold()
            return {'users': [user for user in self.users if wanted in user['displayName'].casefold()]}
        if path == '/rest/api/3/search/jql':
            return {'issues': self.search}
        if path == '/rest/api/3/issue/createmeta/ENG/issuetypes':
            return {'issueTypes': [{'id': '7', 'name': 'Story'}, {'id': '1', 'name': 'Bug'}, {'id': '5', 'name': 'Sub-task', 'subtask': True}]}
        if path.startswith('/rest/api/3/issue/createmeta/ENG/issuetypes/'):
            fields = list(self.create_fields)
            if path.endswith('/1'):
                fields.append({'fieldId': 'customfield_10036', 'name': 'Test Environment', 'required': True,
                               'allowedValues': [{'id': '501', 'value': 'stage1.aws'}, {'id': '502', 'value': 'prod'}]})
            return {'fields': fields}
        match = path.removeprefix('/rest/api/3/issue/').split('/')
        key = match[0]
        if key not in self.issues:
            raise ValueError('unknown issue')
        if len(match) == 1:
            if self.failed_readback and self.writes:
                raise ValueError('fixture readback unavailable')
            return {'key': key, 'fields': copy.deepcopy(self.issues[key])}
        if match[1] == 'editmeta':
            return {'fields': self.editmeta}
        if match[1] == 'transitions':
            return {'transitions': self.transitions}
        raise ValueError('unexpected GET ' + path)

    def write(self, method, url, headers, payload, max_bytes):
        assert headers['Content-Type'] == 'application/json'
        path = urllib.parse.urlsplit(url).path
        self.writes.append((method, path, copy.deepcopy(payload)))
        if method == 'POST' and path == '/rest/api/3/issue':
            key = 'ENG-%d' % (100 + len(self.issues))
            fields = payload['fields']
            self.issues[key] = {**{name: copy.deepcopy(value) for name, value in fields.items()
                                  if name not in self.ignored_create_fields}, 'status': {'name': 'Raw Ideas'}}
            self.issues[key].update(copy.deepcopy(self.reverted_fields))
            return 201, {'key': key, 'id': '1'}
        key = path.split('/')[5]
        issue = self.issues[key]
        if method == 'PUT' and path.endswith('/assignee'):
            issue['assignee'] = {'accountId': payload['accountId']} if payload['accountId'] else None
            return 204, {}
        if method == 'PUT':
            if self.failed_update:
                raise OSError('fixture update outcome unknown')
            for field, value in payload.get('fields', {}).items():
                if field not in self.ignored_update_fields:
                    issue[field] = value
            for field, operations in payload.get('update', {}).items():
                if field in self.ignored_update_fields:
                    continue
                for operation in operations:
                    issue.setdefault(field, []).append(operation['add'] if field == 'labels' else {'id': operation['add']['id']})
            issue.update(copy.deepcopy(self.reverted_fields))
            return 204, {}
        if path.endswith('/transitions'):
            chosen = next(item for item in self.transitions if item['id'] == payload['transition']['id'])
            issue['status'] = {'name': chosen['to']['name']}
            if self.auto_assign_owner:
                issue['assignee'] = {'accountId': OWNER}
            return self.transition_status, {}
        if path.endswith('/comment'):
            return 201, {'id': '555'}
        raise ValueError('unexpected write ' + path)


class JiraFixture(unittest.TestCase):
    def setUp(self):
        self.private = tempfile.TemporaryDirectory()
        self.addCleanup(self.private.cleanup)
        self.remote = FakeJira()
        self.session = ActionSession(Path(self.private.name), 'teams-message-1')

    def knowledge(self, **atlassian):
        knowledge = Knowledge({'atlassian': {'base_url': BASE, 'env_file': 'unused', 'projects': ['ENG', 'INC'], **atlassian}},
                              transport=self.remote.get)
        knowledge._credentials = lambda: (BASE, {'Authorization': 'Basic fixture', 'Accept': 'application/json'})
        return knowledge

    def actions(self, **atlassian):
        return JiraIssueActions(self.knowledge(**atlassian), session=self.session,
                                requester=Requester('Sam Patel', 'https://teams.microsoft.com/l/message/c/1'),
                                writer=self.remote.write)

    PROOF = [Source('datadog-log-1', 'web-api ERROR NullPointerException in RetryService', 'trace', 'https://app.datadoghq.com/logs?x=1', 'datadog'),
             Source('image-1', 'Screenshot of the failing widget', '', '', 'image')]

    def create(self, **options):
        values = {'evidence': self.PROOF, 'environment': 'stage1', **options}
        return self.actions().create_issue('ENG', values.pop('issue_type', 'Story'), values.pop('summary', 'Copilot widget retry crashes on resend'),
                                           'The widget crashes when resending.', **values)

    def writes(self, method=None):
        return [item for item in self.remote.writes if method is None or item[0] == method]


class UpdateTests(JiraFixture):
    def test_ignored_adf_append_or_dictionary_value_never_verifies(self):
        self.remote.users.append({'accountId': '557058:another-account', 'displayName': 'Another Engineer'})
        for fields in ({'description_append': 'Reproduced on stage1.'}, {'priority': 'Critical'},
                       {'assignee': 'Another Engineer'}):
            with self.subTest(fields=fields):
                self.remote.ignored_update_fields = {'description', 'priority', 'assignee'}
                receipt = self.actions().update_issue('ENG-7', fields)
                self.assertTrue(receipt_fields(receipt)['verified'].startswith('ALARM:'))
                self.assertEqual(receipt.url, BASE + '/browse/ENG-7')

    def test_readback_checks_the_entire_append_and_preserves_existing_values(self):
        original = copy.deepcopy(self.remote.issues['ENG-7'])
        self.remote.reverted_fields = {'description': doc('Original description.' + ATTRIBUTION + 'x' * 250)}
        receipt = self.actions().update_issue('ENG-7', {'description_append': 'x' * 250 + 'missing suffix'})
        self.assertIn('description', receipt_fields(receipt)['verified'])
        self.remote.reverted_fields = {'labels': ['qa'], 'components': [{'id': '13102'}]}
        receipt = self.actions().update_issue('ENG-7', {'labels_add': ['qa'], 'components_add': ['web-app']})
        self.assertIn('labels', receipt_fields(receipt)['verified'])
        self.assertIn('components', receipt_fields(receipt)['verified'])
        self.assertEqual(original['labels'], ['copilot'])

    def test_reverted_dictionary_field_is_not_confused_with_adf(self):
        self.remote.reverted_fields = {'priority': {'id': '3', 'name': 'Moderate'}}
        receipt = self.actions().update_issue('ENG-7', {'priority': 'Critical'})
        self.assertIn('priority', receipt_fields(receipt)['verified'])
        self.assertNotIn('fields_verified', receipt.text)

    def test_readback_checks_links_and_format_in_the_requested_adf_content(self):
        actual = doc(ATTRIBUTION)
        actual['content'].append({'type': 'paragraph', 'content': [
            {'type': 'text', 'text': 'https://expected.example/steps',
             'marks': [{'type': 'link', 'attrs': {'href': 'https://different.example/steps'}}]}]})
        self.remote.reverted_fields = {'customfield_10031': actual}
        receipt = self.actions().update_issue('ENG-7', {'testing_instructions_append': 'https://expected.example/steps'})
        self.assertIn('customfield_10031', receipt_fields(receipt)['verified'])

    def test_additive_update_appends_description_adds_labels_and_records_who_asked(self):
        receipt = self.actions().update_issue('eng-7', {
            'summary': 'Copilot retry hardening', 'description_append': 'Reproduced on stage1.', 'labels_add': ['copilot', 'qa'],
            'components_add': ['web-app'], 'priority': 'Critical', 'story_points': 3,
            'team': example_organization.PROFILE.owner_team_id, 'testing_instructions_append': '- open the widget'})
        method, path, payload = self.writes('PUT')[0]
        self.assertEqual(path, '/rest/api/3/issue/ENG-7')
        self.assertEqual(payload['update']['labels'], [{'add': 'qa'}])
        self.assertEqual(payload['update']['components'], [{'add': {'id': '13102'}}])
        self.assertEqual(payload['fields']['priority'], {'id': '2'})
        self.assertEqual(payload['fields']['customfield_10035'], 3)
        description = payload['fields']['description']
        self.assertEqual(description['content'][0], doc('Original description.')['content'][0])
        self.assertTrue(adf_text(description).startswith('Original description.' + ATTRIBUTION))
        self.assertNotIn(None, payload['fields'].values())
        comment = self.writes('POST')[0]
        self.assertEqual(comment[1], '/rest/api/3/issue/ENG-7/comment')
        self.assertTrue(adf_text(comment[2]['body']).startswith(ATTRIBUTION))
        fields = receipt_fields(receipt)
        self.assertEqual((fields['kind'], fields['target'], fields['verified']), ('jira_update', 'ENG-7', 'fields_verified'))
        self.assertEqual(fields['attribution'], ATTRIBUTION)

    def test_never_clears_refuses_unknown_fields_and_values_outside_jira_choices(self):
        for fields, message in (({'summary': ''}, 'never cleared'), ({'labels_add': []}, 'never cleared'),
                                ({'resolution': 'Done'}, 'supported fields'), ({'priority': 'Blocker'}, 'not an allowed'),
                                ({'story_points': 13}, '1, 2, 3, 5 or 8'), ({'labels_add': ['two words']}, 'spaces'),
                                ({'team': 'Team 2'}, 'team id'), ({'rc_ready_prs_append': 'x'}, 'not editable'),
                                ({'summary': 'token: sk-' + 'a' * 30}, 'credential')):
            with self.subTest(fields=fields), self.assertRaisesRegex(AtlassianActionError, message):
                self.actions().update_issue('ENG-7', fields)
        self.assertEqual(self.remote.writes, [])

    def test_assignee_is_verified_and_never_the_owner(self):
        for owner in ('Alex Rivera', OWNER):
            with self.subTest(owner=owner), self.assertRaisesRegex(AtlassianActionError, 'never assigned to the owner'):
                self.actions().update_issue('ENG-7', {'assignee': owner})
        self.remote.issues['ENG-7']['assignee'] = None
        self.actions().update_issue('ENG-7', {'assignee': 'Sam Patel'})
        self.assertEqual(self.writes('PUT')[0][2]['fields']['assignee'], {'accountId': SAM})

    def test_project_allowlist_is_required_and_enforced(self):
        with self.assertRaisesRegex(AtlassianActionError, 'allowlist'):
            self.actions().update_issue('HR-1', {'summary': 'x'})
        with self.assertRaisesRegex(AtlassianActionError, 'allowlist'):
            self.actions(projects=[]).update_issue('ENG-7', {'summary': 'x'})

    def test_dry_run_builds_the_payload_without_writing(self):
        key, _issue, body, expect, attribution = self.actions().build_update('ENG-7', {'labels_add': ['qa']})
        self.assertEqual((key, body, attribution), ('ENG-7', {'update': {'labels': [{'add': 'qa'}]}}, ATTRIBUTION))
        self.assertEqual(self.remote.writes, [])


class OwnerAssigneeTests(JiraFixture):
    FIRST_ACCOUNT, SECOND_ACCOUNT = '557058:0b1c2d3e-0000-4000-8000-000000000001', '557058:0b1c2d3e-0000-4000-8000-000000000002'

    def test_raw_owner_account_ids_are_refused_even_under_another_display_name(self):
        self.assertEqual(example_organization.PROFILE.owner_account_ids, {self.FIRST_ACCOUNT, self.SECOND_ACCOUNT})
        self.remote.users += [{'accountId': self.FIRST_ACCOUNT, 'displayName': 'A. R.'}, {'accountId': self.SECOND_ACCOUNT, 'displayName': 'Rivera'}]
        for account in (self.FIRST_ACCOUNT, self.SECOND_ACCOUNT):
            with self.subTest(account=account), self.assertRaisesRegex(AtlassianActionError, 'never assigned to the owner'):
                self.actions().update_issue('ENG-7', {'assignee': account})
            with self.subTest(create=account), self.assertRaisesRegex(AtlassianActionError, 'never assigned to the owner'):
                JiraIssueActions(self.knowledge(), session=self.session, requester=Requester('Sam'),
                                 writer=self.remote.write).create_issue('ENG', 'Story', 'Widget retry crash', 'x', evidence=self.PROOF,
                                                                         fields={'assignee': account})
        self.assertEqual(self.remote.writes, [])

    def test_raw_account_ids_are_looked_up_and_an_unverifiable_one_is_refused(self):
        self.remote.users.append({'accountId': '557058:alex-alias', 'displayName': 'Alex E.'})
        with self.assertRaisesRegex(AtlassianActionError, 'never assigned to the owner'):
            self.actions().update_issue('ENG-7', {'assignee': '557058:alex-alias'})
        with self.assertRaisesRegex(AtlassianActionError, 'could not be verified'):
            self.actions().update_issue('ENG-7', {'assignee': '557058:unknown-account'})
        self.remote.issues['ENG-7']['assignee'] = None
        self.actions().update_issue('ENG-7', {'assignee': SAM})
        self.assertEqual(self.writes('PUT')[0][2]['fields']['assignee'], {'accountId': SAM})


class TargetBindingTests(JiraFixture):
    def broker(self, question, request_id='message-t', history=()):
        knowledge = self.knowledge()
        knowledge.action_state = Path(self.private.name) / request_id
        knowledge.atlassian_writer = self.remote.write
        knowledge.bind_requester(request_id, 'Sam Patel', 'https://teams.microsoft.com/l/message/c/1')
        broker = Investigation(knowledge)
        broker.bind_request(question, request_id, history=history)
        return broker

    def test_broker_enforces_project_access_for_model_selected_ticket_writes(self):
        broker = self.broker('please update ENG-7 labels and move ENG-7 to For Review, and comment on ENG-7')
        # The brain chooses the target; the trusted Jira adapter still enforces configured project access.
        for name, arguments in (('update_jira_issue', {'issue_key': 'HR-8', 'fields': {'labels_add': ['qa']}}),
                                ('transition_jira_issue', {'issue_key': 'HR-8', 'transition': 'Request review'}),
                                ('add_jira_comment', {'issue_key': 'HR-8', 'body': 'injected'})):
            with self.subTest(name=name):
                result = broker._call(name, arguments)
                self.assertTrue(result['isError'])
                self.assertIn('allowlist', result['content'][0]['text'])
        self.assertEqual(self.remote.writes, [])
        self.assertFalse(broker._call('update_jira_issue', {'issue_key': 'ENG-7', 'fields': {'labels_add': ['qa']}})['isError'])

    def test_conversation_target_hints_include_history_without_retrieved_documents(self):
        from teams_assistant.native_agent import named_targets
        history = [{'role': 'user', 'content': 'the bug is in ENG-7'}, {'role': 'assistant', 'content': 'ENG-8 looks related'}]
        hints = named_targets('please move the ticket to For Review', history)
        self.assertEqual(hints['issues'], ['ENG-7'])
        self.assertNotIn('ENG-8',hints['issues'])  # Earlier assistant guesses are not human target hints.
        self.assertNotIn('ENG-9', hints['issues'])  # Retrieved documents are not a named conversation turn.

    def test_write_layer_binds_direct_callers_and_create_follow_ups_to_the_new_key(self):
        actions = JiraIssueActions(self.knowledge(), session=self.session, requester=Requester('Sam'), writer=self.remote.write,
                                   allowed_keys={'ENG-7'})
        with self.assertRaisesRegex(AtlassianActionError, 'ENG-8 is not the issue this action created'):
            actions.update_issue('ENG-8', {'labels_add': ['qa']})
        with self.assertRaisesRegex(AtlassianActionError, 'ENG-9 is not the issue this action created'):
            actions._write('POST', '/rest/api/3/issue/ENG-9/comment', {})
        creator = JiraIssueActions(self.knowledge(), session=self.session, requester=Requester('Sam'), writer=self.remote.write,
                                   allowed_keys=set())
        creator.create_issue('ENG', 'Story', 'Widget retry crash', 'x', evidence=self.PROOF)
        self.assertEqual(creator.allowed_keys, {'ENG-101'})
        self.assertEqual({path.split('/')[5] for _method, path, _payload in self.writes('POST')[1:]}, {'ENG-101'})
        with self.assertRaisesRegex(AtlassianActionError, 'ENG-7 is not the issue this action created'):
            creator._write('PUT', '/rest/api/3/issue/ENG-7', {})


class TransitionTests(JiraFixture):
    def test_moves_by_transition_or_destination_name_with_attribution(self):
        receipt = self.actions().transition_issue('ENG-7', 'for review')
        self.assertEqual(self.writes('POST')[0][2], {'transition': {'id': '881'}})
        self.assertIn('Moved from In Dev to For Review.', adf_text(self.writes('POST')[1][2]['body']))
        fields = receipt_fields(receipt)
        self.assertEqual((fields['kind'], fields['version'], fields['verified']), ('jira_transition', 'For Review', 'status_verified'))
        self.assertIn('rules:', receipt.text)

    def test_close_done_and_qa_destinations_are_refused_and_qa_tickets_stay_put(self):
        for name in ('Close', 'Closed', 'Start Testing', 'In QA'):
            with self.subTest(name=name), self.assertRaisesRegex(AtlassianActionError, 'Waiting for QA'):
                self.actions().transition_issue('ENG-7', name)
        self.remote.issues['ENG-7']['status'] = {'name': 'In QA'}
        with self.assertRaisesRegex(AtlassianActionError, 'QA owns it'):
            self.actions().transition_issue('ENG-7', 'Request review')
        self.assertEqual(self.remote.writes, [])

    def test_self_loops_unknown_names_and_required_fields_are_refused(self):
        self.remote.issues['ENG-7']['status'] = {'name': 'On Hold'}
        with self.assertRaisesRegex(AtlassianActionError, 'Available: Request review'):
            self.actions().transition_issue('ENG-7', 'On Hold')
        with self.assertRaisesRegex(AtlassianActionError, 'requires Assessors'):
            self.actions().transition_issue('ENG-7', 'Needs fields')
        self.assertEqual(self.remote.writes, [])

    def test_owner_auto_assignment_is_restored_and_a_400_that_applied_is_believed(self):
        self.remote.auto_assign_owner = True
        self.remote.transition_status = 400
        receipt = self.actions().transition_issue('ENG-7', 'Request review')
        self.assertEqual(self.remote.issues['ENG-7']['assignee'], {'accountId': SAM})
        self.assertIn('owner auto-assignment restored', receipt.text)
        self.assertEqual(receipt_fields(receipt)['verified'], 'status_verified')

    def test_rule_text_comes_from_policies(self):
        self.assertEqual(policies.refused_transition('In Dev', 'For Review'), '')
        self.assertIn('never closed', policies.refused_transition('In Dev', 'Anything', 'done'))
        self.assertIn('QA owns it', policies.refused_transition('Acceptance', 'In Dev'))


class CreateTests(JiraFixture):
    def test_incomplete_create_keeps_identity_and_reports_each_missing_requested_field(self):
        self.remote.ignored_create_fields = {'labels', 'customfield_10035', 'customfield_10034'}
        receipt = self.create(fields={'labels_add': ['copilot'], 'story_points': 3})
        fields = receipt_fields(receipt)
        self.assertEqual(fields['target'], 'ENG-101')
        self.assertEqual(receipt.url, BASE + '/browse/ENG-101')
        for field in ('labels', 'customfield_10035', 'customfield_10034'):
            self.assertIn(field, fields['verified'])
        self.assertEqual(len([write for write in self.writes('POST') if write[1] == '/rest/api/3/issue']), 1)
        self.assertEqual(receipt_fields(self.session.receipts[-1]), fields)

    def test_create_checks_description_body_beyond_attribution(self):
        self.remote.reverted_fields = {'description': doc(ATTRIBUTION)}
        receipt = self.create()
        self.assertIn('description', receipt_fields(receipt)['verified'])
        self.assertNotEqual(receipt_fields(receipt)['verified'], 'created')

    def test_create_verifies_the_default_team_as_an_id_or_identifier_object(self):
        self.remote.reverted_fields = {'customfield_10034': {'id': example_organization.PROFILE.owner_team_id}}
        receipt = self.create()
        self.assertEqual(receipt_fields(receipt)['verified'], 'created')

    def test_ignored_deferred_fields_are_reported_on_created_issue(self):
        self.remote.create_fields = [field for field in self.remote.create_fields
                                     if field['fieldId'] not in ('customfield_10035', 'labels', 'customfield_10034')]
        self.remote.ignored_update_fields = {'customfield_10035', 'labels', 'customfield_10034'}
        receipt = self.create(fields={'story_points': 5, 'labels_add': ['copilot']})
        for field in ('customfield_10035', 'labels', 'customfield_10034'):
            self.assertIn(field, receipt_fields(receipt)['verified'])
        self.assertEqual(receipt_fields(receipt)['target'], 'ENG-101')
        self.assertEqual(len(self.writes('PUT')), 1)

    def test_unknown_deferred_write_keeps_created_issue_and_never_recreates(self):
        self.remote.create_fields = [field for field in self.remote.create_fields if field['fieldId'] != 'labels']
        self.remote.failed_update = True
        receipt = self.create(fields={'labels_add': ['copilot']})
        self.assertEqual(receipt_fields(receipt)['target'], 'ENG-101')
        self.assertIn('labels', receipt_fields(receipt)['verified'])
        self.assertIn('deferred write unconfirmed', receipt.text)
        self.assertEqual(len([write for write in self.writes('POST') if write[1] == '/rest/api/3/issue']), 1)
        self.assertEqual(len(self.session.receipts), 1)

    def test_deferred_append_preserves_server_default_and_verifies_all_text(self):
        original_write = self.remote.write
        def create_with_default(method, url, headers, payload, max_bytes):
            response = original_write(method, url, headers, payload, max_bytes)
            if method == 'POST' and urllib.parse.urlsplit(url).path == '/rest/api/3/issue':
                self.remote.issues[response[1]['key']]['customfield_10031'] = doc('Server instructions. ')
            return response
        self.remote.write = create_with_default
        receipt = self.create(fields={'testing_instructions_append': 'Requested steps.'})
        self.assertEqual(receipt_fields(receipt)['verified'], 'created')
        self.assertEqual(adf_text(self.remote.issues['ENG-101']['customfield_10031']),
                         'Server instructions. ' + ATTRIBUTION + 'Requested steps.')

    def test_unavailable_create_readback_keeps_the_created_issue_receipt(self):
        self.remote.failed_readback = True
        receipt = self.create()
        self.assertEqual(receipt_fields(receipt)['verified'], 'unverified: re-fetch failed')
        self.assertEqual(receipt_fields(receipt)['target'], 'ENG-101')
        self.assertEqual(receipt.url, BASE + '/browse/ENG-101')
        self.assertEqual(len([write for write in self.writes('POST') if write[1] == '/rest/api/3/issue']), 1)


    def test_proven_issue_is_created_with_attribution_evidence_team_and_reviewer_tags(self):
        receipt = self.create(fields={'story_points': 3, 'labels_add': ['copilot']})
        method, path, payload = self.writes('POST')[0]
        fields = payload['fields']
        self.assertEqual((path, fields['project'], fields['issuetype']), ('/rest/api/3/issue', {'key': 'ENG'}, {'id': '7'}))
        self.assertEqual(fields['customfield_10034'], example_organization.PROFILE.owner_team_id)
        self.assertEqual((fields['customfield_10035'], fields['labels']), (3, ['copilot']))
        self.assertNotIn('customfield_10038', fields)
        text = adf_text(fields['description'])
        self.assertTrue(text.startswith(ATTRIBUTION))
        self.assertIn('Evidence:', text)
        self.assertIn('https://app.datadoghq.com/logs?x=1', text)
        self.assertIn('Environment: stage1', text)
        mention = self.writes('POST')[1][2]['body']['content'][0]['content']
        self.assertEqual([node['attrs']['id'] for node in mention if node['type'] == 'mention'],
                         [account for account, _name in example_organization.PROFILE.new_ticket_mentions])
        self.assertEqual(mention[-1]['text'], 'new ticket added.')
        fields = receipt_fields(receipt)
        self.assertEqual((fields['kind'], fields['target'], fields['verified']), ('jira_create', 'ENG-101', 'created'))
        self.assertEqual(receipt.url, BASE + '/browse/ENG-101')

    def test_fields_missing_from_the_create_screen_are_set_right_after_creation(self):
        self.remote.create_fields = [item for item in self.remote.create_fields if item['fieldId'] not in ('customfield_10035', 'labels')]
        receipt = self.create(fields={'story_points': 5, 'labels_add': ['copilot']})
        self.assertNotIn('customfield_10035', self.writes('POST')[0][2]['fields'])
        method, path, payload = self.writes('PUT')[0]
        self.assertEqual((path, payload['fields']['customfield_10035']), ('/rest/api/3/issue/ENG-101', 5))
        self.assertEqual(payload['update']['labels'], [{'add': 'copilot'}])
        self.assertIn('deferred write accepted: labels_add, story_points', receipt.text)
        with self.assertRaisesRegex(AtlassianActionError, '1, 2, 3, 5 or 8'):
            self.create(fields={'story_points': 4})

    def test_unproven_issues_are_never_created(self):
        for evidence in ([], [Source('work-1', 'RetryService.java', 'code', '', 'local')],
                         [Source('jira-ENG-1', 'ENG-1', 'ticket', BASE + '/browse/ENG-1', 'jira')],
                         [self.PROOF[0], Source('web-1', 'Docs', '', 'https://example.com', 'web')]):
            with self.subTest(evidence=[item.origin for item in evidence]), self.assertRaisesRegex(AtlassianActionError, 'proven issue'):
                self.create(evidence=evidence)
        check = Source('action-check-' + 'a' * 24, 'Isolated unittest', 'exited with code 1', '', 'action')
        self.create(evidence=[check])
        self.assertEqual(len(self.writes('POST')), 2)

    def test_matching_existing_ticket_is_acknowledged_not_duplicated(self):
        self.remote.search = [{'key': 'ENG-88', 'fields': {'summary': 'Copilot widget retry crashes after resend'}}]
        with self.assertRaisesRegex(AtlassianActionError, 'ENG-88 .* Acknowledge it'):
            self.create()
        self.assertEqual(self.remote.writes, [])
        self.create(distinct_from=['ENG-88'])
        self.remote.search = [{'key': 'ENG-90', 'fields': {'summary': 'Billing export timeout'}}]
        self.create()
        self.assertEqual(len(self.writes('POST')), 4)

    def test_missing_required_fields_are_reported_with_allowed_values(self):
        with self.assertRaisesRegex(AtlassianActionError, r'Test Environment \(stage1\.aws, prod\)'):
            self.create(issue_type='Bug')
        self.create(issue_type='Bug', fields={'test_environment': ['stage1.aws']})
        self.assertEqual(self.writes('POST')[0][2]['fields']['customfield_10036'], [{'id': '501'}])

    def test_environment_and_project_are_validated(self):
        with self.assertRaisesRegex(AtlassianActionError, 'environment must be'):
            self.create(environment='staging-ish')
        with self.assertRaisesRegex(AtlassianActionError, 'allowlist'):
            self.actions().create_issue('HR', 'Story', 'x', 'y', evidence=self.PROOF)


class ReceiptClaimTests(JiraFixture):
    def test_pinned_jira_requirement_vectors(self):
        path = Path(__file__).resolve().parents[1] / 'apps/teams-assistant/workflow-requirements.contract.json'
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         'dbcdf54942be66c2c03bf1a4cda41d30946460d7e97ea398abd9b928a93a8858')
        vectors = {item['id']: item for item in json.loads(path.read_text())['vectors']}
        self.assertIn('never claim fields_verified', vectors['jira_ignored_update']['expect'])
        self.assertIn('never claim all requested fields verified', vectors['jira_incomplete_create']['expect'])
        self.remote.ignored_update_fields = {'priority'}
        self.assertNotEqual(receipt_fields(self.actions().update_issue('ENG-7', {'priority': 'Critical'}))['verified'], 'fields_verified')
        self.remote.ignored_create_fields = {'labels'}
        self.assertNotEqual(receipt_fields(self.create(fields={'labels_add': ['qa']}))['verified'], 'created')

    def test_claims_need_a_matching_kind_and_key(self):
        update = self.actions().update_issue('ENG-7', {'labels_add': ['qa']})
        moved = self.actions().transition_issue('ENG-7', 'Request review')
        created = self.create()
        receipts = self.session.receipts
        self.assertEqual([item.id for item in receipts], [update.id, moved.id, created.id])
        self.assertTrue(receipt_supports('updated', 'ENG-7', receipts))
        self.assertTrue(receipt_supports('moved', 'ENG-7 to For Review', receipts))
        self.assertTrue(receipt_supports('created', 'ENG-101', receipts))
        self.assertTrue(receipt_supports('created', 'a ticket for the crash', receipts))
        self.assertFalse(receipt_supports('created', 'ENG-7', receipts))
        self.assertFalse(receipt_supports('moved', 'ENG-8 to For Review', receipts))
        self.assertFalse(receipt_supports('closed', 'ENG-7', receipts))
        self.assertFalse(receipt_supports('updated', 'ENG-7', [created]))
        self.assertFalse(receipt_supports('updated', 'the ticket', []))


class GrantAndBrokerTests(JiraFixture):
    def test_owner_switch_gates_issue_tools_without_keyword_grants(self):
        self.assertLessEqual({'update_jira_issue', 'transition_jira_issue', 'create_jira_issue'}, set(tools_for({})))
        disabled = set(tools_for({'reply_behavior': {'jira_issue_writes': False}}))
        self.assertFalse({'update_jira_issue', 'transition_jira_issue', 'create_jira_issue', 'move_jira_issue_sprint'} & disabled)
        self.assertLessEqual(set(DEFAULT_TOOLS), disabled)
        with self.assertRaises(ValueError):
            tools_for({'reply_behavior': {'jira_issue_writes': 'yes'}})

    def test_broker_runs_issue_tools_and_resolves_evidence_ids_from_this_request(self):
        knowledge = self.knowledge()
        knowledge.action_state = Path(self.private.name) / 'broker'
        knowledge.atlassian_writer = self.remote.write
        knowledge.bind_requester('message-9', 'Sam Patel', 'https://teams.microsoft.com/l/message/c/1')
        broker = Investigation(knowledge)
        broker.bind_request('Investigate why the copilot widget fails on stage1 and file a ticket', 'message-9')
        tools = {item['name']: item for item in broker._request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']}
        self.assertFalse(tools['create_jira_issue']['annotations']['readOnlyHint'])
        self.assertIn('transition_jira_issue', tools)
        arguments = {'project': 'ENG', 'issue_type': 'Story', 'summary': 'Copilot widget retry crashes on resend',
                     'description': 'Crash on resend.', 'evidence_source_ids': ['datadog-log-1']}
        refused = broker._call('create_jira_issue', arguments)
        self.assertIn('evidence_source_ids must name sources returned', refused['content'][0]['text'])
        broker.sources.append(self.PROOF[0])
        created = json.loads(broker._call('create_jira_issue', arguments)['content'][0]['text'])
        self.assertEqual(created['sources'][-1]['origin'], 'action')
        self.assertEqual(receipt_fields(broker.action_session.receipts[0])['kind'], 'jira_create')
        self.assertIn('transition_jira_issue', broker.tool_names)


if __name__ == '__main__':
    unittest.main()
