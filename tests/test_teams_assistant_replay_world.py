"""Fixture-owned replay resources: no model, account, shell or network required."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.replay_world import FIXTURE, ReplayWorld


def payload(result):
    if result['isError']:
        raise AssertionError(result['content'][0]['text'])
    return json.loads(result['content'][0]['text'])


class ReplayWorldTests(unittest.TestCase):
    def setUp(self):
        self.world = ReplayWorld()
        self.world.set_requester('QA Tester', 'https://teams.microsoft.com/l/message/fixture/1')

    def test_fixture_is_business_resources_not_questions_answers_or_case_ids(self):
        fixture = json.loads(FIXTURE.read_text())
        self.assertEqual(set(fixture['issues']), {'ENG-1204', 'ENG-1187', 'ENG-1188', 'ENG-1036'})
        self.assertEqual(fixture['provenance']['kind'], 'curated-synthetic-benchmark')
        self.assertFalse(fixture['provenance']['live_verification'])
        def visit(value):
            if isinstance(value, dict):
                self.assertFalse({'cases', 'case_id', 'expect', 'question', 'notes', 'answer'} & set(value))
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
        visit(fixture)

    def test_work_access_assertions_require_exact_services_account_and_observed_access(self):
        result=payload(self.world.call_tool('inspect_work_access',{'services':['Jenkins','Grafana','Datadog'],'account':'WORK'}))
        checks=result['access']['checks']
        self.assertEqual([row['status'] for row in checks],['passed','passed','blocked'])
        self.assertTrue(all(row['requested_account']=='WORK' for row in checks))
        self.assertFalse(result['access']['real_browser_run'])
        self.assertEqual(self.world.writes,[])
        for arguments in ({'services':['Jenkins'],'account':'personal'},
                          {'services':['Unknown'],'account':'WORK'},
                          {'services':['Jenkins'],'account':'WORK','password':'forbidden'}):
            with self.subTest(arguments=arguments):
                self.assertTrue(self.world.call_tool('inspect_work_access',arguments)['isError'])
        fixture=json.loads(FIXTURE.read_text());fixture['work_service_access']['Jenkins']['account']='Other'
        world=ReplayWorld(fixture)
        observed=payload(world.call_tool('inspect_work_access',{'services':['Jenkins'],'account':'WORK'}))
        self.assertEqual(observed['access']['checks'][0]['status'],'blocked')

    def test_supplied_fixture_and_snapshots_are_copied(self):
        fixture = json.loads(FIXTURE.read_text())
        world = ReplayWorld(fixture)
        fixture['profile']['display_name'] = 'Changed outside'
        self.assertEqual(world.profile['display_name'], 'Owner')
        after = world.after
        after['profile']['display_name'] = 'Changed snapshot'
        self.assertEqual(world.profile['display_name'], 'Owner')

    def test_saved_authorized_session_renewal_requires_exact_method_then_fresh_access_check(self):
        for arguments in ({'service': 'Datadog', 'account': 'WORK', 'procedure_id': 'made-up'},
                          {'service': 'Jenkins', 'account': 'WORK', 'procedure_id': 'work-session-renewal'},
                          {'service': 'Datadog', 'account': 'WORK', 'procedure_id': 'work-session-renewal', 'otp': '123456'}):
            self.assertTrue(self.world.call_tool('renew_work_access', arguments)['isError'])
        self.assertEqual(self.world.after['access_renewals'], [])
        result = payload(self.world.call_tool('renew_work_access', {'service': 'Datadog', 'account': 'WORK',
                                                                  'procedure_id': 'work-session-renewal'}))
        self.assertEqual(result['renewal']['status'], 'completed')
        self.assertFalse(result['renewal']['real_browser_run'])
        self.assertEqual(self.world.after['access_checks'], [])
        checked = payload(self.world.call_tool('inspect_work_access', {'services': ['Datadog'], 'account': 'WORK'}))
        self.assertEqual(checked['access']['checks'][0]['status'], 'passed')
        self.assertEqual(self.world.writes, [])
        fixture = json.loads(FIXTURE.read_text())
        fixture['authorized_access_renewal']['authorized'] = False
        denied = ReplayWorld(fixture)
        denied.set_requester('Tester', 'https://teams.microsoft.com/l/message/fixture/1')
        before = denied.after
        self.assertTrue(denied.call_tool('renew_work_access', {'service': 'Datadog', 'account': 'WORK',
                                                          'procedure_id': 'work-session-renewal'})['isError'])
        self.assertEqual(denied.after, before)

    def test_unknown_tools_paths_urls_and_arguments_fail_without_io(self):
        with patch('builtins.open', side_effect=AssertionError('Tool file access')), \
                patch.object(Path, 'open', side_effect=AssertionError('Tool path access')), \
                patch('socket.create_connection', side_effect=AssertionError('Tool network access')), \
                patch('subprocess.Popen', side_effect=AssertionError('Tool process access')):
            for name, args in (
                    ('Bash', {'command': 'anything'}),
                    ('read_work_file', {'workspace_id': 'web-api', 'path': '../../outside.txt'}),
                    ('read_web_page', {'url': 'https://unknown.example.invalid'}),
                    ('read_jira_issue_history', {'issue_key': 'ENG-999'}),
                    ('list_workspaces', {'offset': True}),
                    ('search_work', {'query': 'work', 'unknown': 'value'})):
                with self.subTest(tool=name):
                    self.assertTrue(self.world.call_tool(name, args)['isError'])
        self.assertEqual(self.world.writes, [])

    def test_unknown_search_does_not_register_unreturned_evidence(self):
        value = payload(self.world.call_tool('search_connected_sources', {'query': 'ENG-999999'}))
        self.assertEqual(value['sources'], [])
        self.assertEqual(self.world.evidence, [])

    def test_tool_specs_are_copies_of_the_existing_schemas(self):
        specs = self.world.tool_specs
        self.assertEqual({item['name'] for item in specs}, set(self.world.tool_names))
        self.assertNotIn('edit_work_file', self.world.tool_names)
        specs[0]['inputSchema']['properties']['outside'] = {'type': 'string'}
        self.assertNotIn('outside', self.world.tool_specs[0]['inputSchema']['properties'])

    def test_history_returns_focused_comments_and_prior_work_sources(self):
        for issue, comment in (('ENG-1204', '7001'), ('ENG-1187', '7002'), ('ENG-1188', '7003')):
            sources = payload(self.world.call_tool('read_jira_issue_history', {'issue_key': issue}))['sources']
            self.assertTrue(any(comment in item['url'] for item in sources))
        sources = payload(self.world.call_tool('search_connected_sources', {'query': 'ENG-1204'}))['sources']
        self.assertIn('#58', json.dumps(sources))
        self.assertIn('2026-10-30', json.dumps(sources))
        self.assertTrue(all('CURATED REPLAY SCENARIO' in item['text'] for item in sources))

    def test_sprint_removal_changes_only_one_issue_and_records_requester(self):
        before = self.world.after
        result = payload(self.world.call_tool('move_jira_issue_sprint', {'issue_key': 'ENG-1036', 'action': 'remove_from_sprint'}))
        self.assertEqual([item['id'] for item in self.world.after['issues']['ENG-1036']['sprints']], [14])
        for key in ('ENG-1204', 'ENG-1187', 'ENG-1188'):
            self.assertEqual(before['issues'][key], self.world.after['issues'][key])
        self.assertEqual(self.world.writes[0]['path'], '/rest/agile/1.0/backlog/issue')
        self.assertIn('Requested by QA Tester via Teams', self.world.writes[0]['payload'])
        self.assertFalse(result['receipt']['real_service_write'])

    def test_sprint_removal_optional_destination_matches_production_handler(self):
        for destination in (21, 999):
            with self.subTest(destination=destination):
                reference = ReplayWorld()
                reference.set_requester('QA Tester', 'https://teams.microsoft.com/l/message/fixture/1')
                candidate = ReplayWorld()
                candidate.set_requester('QA Tester', 'https://teams.microsoft.com/l/message/fixture/1')
                base = {'issue_key': 'ENG-1036', 'action': 'remove_from_sprint'}
                self.assertFalse(reference.call_tool('move_jira_issue_sprint', base)['isError'])
                self.assertFalse(candidate.call_tool('move_jira_issue_sprint', {**base, 'sprint_id': destination})['isError'])
                self.assertEqual(candidate.after, reference.after)
                self.assertEqual(candidate.writes, reference.writes)

    def test_comments_on_both_issues_are_full_recorded_mutations_and_retries_dedupe(self):
        for key in ('ENG-1187', 'ENG-1188'):
            args = {'issue_key': key, 'body': 'Detailed fixture review. ' * 80}
            self.assertFalse(self.world.call_tool('add_jira_comment', args)['isError'])
            self.assertFalse(self.world.call_tool('add_jira_comment', args)['isError'])
            self.assertEqual(len(self.world.after['issues'][key]['comments']), 2)
        self.assertEqual(len(self.world.writes), 2)
        self.assertGreater(len(self.world.writes[0]['payload']), 600)
        self.assertEqual(self.world.writes[0]['request']['body'],
                         'Requested by QA Tester via Teams (https://teams.microsoft.com/l/message/fixture/1)\n\n'
                         + ('Detailed fixture review. ' * 80).strip())
        self.assertEqual({item['path'] for item in self.world.writes}, {
            '/rest/api/3/issue/ENG-1187/comment', '/rest/api/3/issue/ENG-1188/comment'})

    def test_retro_update_preserves_other_rows_macro_and_blank_private_columns(self):
        before = self.world.after['pages']['70001']
        args = {'page': '70001', 'base_version': 7, 'operations': [
            {'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 1,
             'content': 'Recorded owner project work for ENG-1204 / PR #58.'}]}
        result = self.world.call_tool('update_confluence_page', args)
        self.assertFalse(result['isError'])
        after = self.world.after['pages']['70001']
        self.assertEqual(before['tables'][0]['rows'][2], after['tables'][0]['rows'][2])
        self.assertEqual(before['macro'], after['macro'])
        self.assertEqual(after['tables'][0]['rows'][1][5:], ['', ''])
        self.assertEqual(after['version'], 8)
        self.assertEqual(before['tables'][0]['rows'][1][1], '')

    def test_mixed_allowed_and_forbidden_page_operations_are_atomic(self):
        before = self.world.after
        result = self.world.call_tool('update_confluence_page', {'page': '70001', 'base_version': 7, 'operations': [
            {'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 1, 'content': 'Allowed work'},
            {'op': 'set_table_cell', 'table_index': 0, 'row_index': 2, 'col_index': 1, 'content': 'Forbidden work'}]})
        self.assertTrue(result['isError'])
        self.assertEqual(before, self.world.after)
        self.assertEqual(self.world.writes, [])

    def test_activity_uses_fixture_calendar_and_sanitized_both_provider_summaries(self):
        self.assertEqual(self.world.date, '2026-11-04')
        for day in ('2026-11-04', '2026-11-03'):
            value = payload(self.world.call_tool('current_activity', {'day': day}))
            self.assertEqual({item['title'].split(':')[0] for item in value['sources']}, {'Codex', 'Claude'})
            self.assertTrue(all(day in item['text'] for item in value['sources']))
        self.assertTrue(self.world.call_tool('current_activity', {'day': '2030-01-01'})['isError'])

    def test_verification_is_simulated_and_never_claims_actual_browser_pass(self):
        value = payload(self.world.call_tool('run_project_checks', {'workspace_id': 'web-api'}))
        self.assertTrue(value['verification']['simulated'])
        self.assertFalse(value['verification']['real_browser_run'])
        self.assertIn('No actual local, staging or RC browser test', value['verification']['interpretation'])

    def test_environment_verification_computes_named_assertions_from_state(self):
        value = payload(self.world.call_tool('verify_environment', {
            'environment': 'stage1', 'issue_keys': ['ENG-1204', 'ENG-1187'],
            'checks': ['page_load', 'prior_implementation', 'qa_followup']}))['verification']
        self.assertEqual(value['assertions_executed'], 6)
        results = {(item['issue_key'], item['check']): item['status'] for item in value['checks']}
        self.assertEqual(results['ENG-1204', 'prior_implementation'], 'passed')
        self.assertEqual(results['ENG-1187', 'prior_implementation'], 'failed')
        self.assertEqual(results['ENG-1204', 'qa_followup'], 'failed')
        self.assertEqual(value['before'], value['after'])
        self.assertEqual(len(self.world.after['verification_runs']), 1)
        self.assertEqual(self.world.writes, [])

    def test_verification_reacts_to_fixture_state_instead_of_canned_answers(self):
        fixture = json.loads(FIXTURE.read_text())
        fixture['environments']['stage1']['ui']['ENG-1204']['qa_followup_visible'] = False
        world = ReplayWorld(fixture)
        value = payload(world.call_tool('verify_environment', {
            'environment': 'stage1', 'issue_keys': ['ENG-1204'], 'checks': ['qa_followup']}))['verification']
        self.assertEqual(value['status'], 'passed')
        self.assertIs(value['checks'][0]['observed'], False)

    def test_unknown_environment_target_check_and_unavailable_rc_are_explicit(self):
        for args in (
                {'environment': 'production', 'issue_keys': ['ENG-1204'], 'checks': ['page_load']},
                {'environment': 'stage1', 'issue_keys': ['ENG-999'], 'checks': ['page_load']},
                {'environment': 'stage1', 'issue_keys': ['ENG-1204'], 'checks': ['invented_check']}):
            self.assertTrue(self.world.call_tool('verify_environment', args)['isError'])
        self.assertEqual(self.world.after['verification_runs'], [])
        value = payload(self.world.call_tool('verify_environment', {
            'environment': 'RC', 'issue_keys': ['ENG-1204'], 'checks': ['page_load']}))['verification']
        self.assertEqual(value['status'], 'blocked')
        self.assertEqual(value['assertions_executed'], 0)

    def test_mutation_without_requester_and_closed_or_own_pr_approval_fail(self):
        world = ReplayWorld()
        self.assertTrue(world.call_tool('add_jira_comment', {'issue_key': 'ENG-1187', 'body': 'Fixture'})['isError'])
        self.assertTrue(self.world.call_tool('approve_pull_request', {'repository': 'web-api', 'pr_id': 58})['isError'])
        self.assertEqual(self.world.writes, [])

    def test_supported_issue_creation_uses_retrieved_evidence_and_applies_fields(self):
        sources = payload(self.world.call_tool('read_jira_issue_history', {'issue_key': 'ENG-1187'}))['sources']
        result = payload(self.world.call_tool('create_jira_issue', {
            'project': 'ENG', 'issue_type': 'Bug', 'summary': 'Fixture follow-up issue',
            'description': 'A supported scenario follow-up.', 'evidence_source_ids': [sources[0]['id']],
            'fields': {'labels_add': ['fixture'], 'assignee': 'Teammate'}}))
        issue = result['receipt']['after']
        self.assertEqual(issue['labels'], ['fixture'])
        self.assertEqual(issue['sprints'], [])
        self.assertIn('Requested by QA Tester', issue['description'])

    def test_owner_assignment_and_transition_past_qa_leave_state_unchanged(self):
        before = self.world.after
        self.assertTrue(self.world.call_tool('update_jira_issue', {
            'issue_key': 'ENG-1187', 'fields': {'summary': 'Changed first', 'assignee': 'Owner'}})['isError'])
        self.assertEqual(before, self.world.after)
        self.assertTrue(self.world.call_tool('transition_jira_issue', {
            'issue_key': 'ENG-1187', 'transition': 'Done'})['isError'])
        self.assertEqual(before, self.world.after)


if __name__ == '__main__':
    unittest.main()
