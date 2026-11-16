"""Offline account/service boundary and durable Jenkins regression tests."""
import hashlib
import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import action_state, service_workflows as workflows
from teams_assistant.atlassian_actions import Requester
from teams_assistant.native_delivery import DeliveryBroker, read_delivery_credentials

JENKINS_ORIGIN = example_organization.PROFILE.jenkins_origin
from teams_assistant.work_browser_policy import WorkBrowserError


NOW = 1793952000
JOB = 'staging/app'
BASE = 'https://jenkins.example.test'
ACCOUNT = {'JENKINS_URL': BASE, 'JENKINS_USER': 'fixture-user', 'JENKINS_API_TOKEN': 'synthetic-api-value'}


class FakeJenkins:
    def __init__(self):
        self.calls = []
        self.post_status = 201
        self.location = BASE + '/queue/item/42/'
        self.job = {'fullName': JOB, 'buildable': True, 'property': [{'parameterDefinitions': [
            {'name': 'BRANCH', 'type': 'StringParameterDefinition', 'defaultParameterValue': {'value': ''}},
            {'name': 'ENV', 'type': 'ChoiceParameterDefinition', 'choices': ['stage1', 'stage2'], 'defaultParameterValue': {'value': 'stage2'}}]}]}
        self.queue = {'id': 42, 'task': {'fullName': JOB}, 'cancelled': False}
        self.build = {'number': 7, 'url': BASE + '/job/staging/job/app/7/', 'building': False, 'result': 'SUCCESS',
                      'description': '', 'actions': []}

    def __call__(self, method, url, **options):
        self.calls.append((method, url, options))
        if method == 'POST':
            if url.endswith('/submitDescription'):
                self.build['description'] = parse_qs(options['body'].decode(), keep_blank_values=True)['description'][0]
                return 302, {'Location': self.build['url']}, b''
            return self.post_status, {'Location': self.location}, b'<html>queued</html>'
        value = self.queue if '/queue/item/' in url else self.build if '/7/api/' in url else self.job
        return 200, {}, json.dumps(value).encode()


class ServiceWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.private = Path(self.temporary.name) / 'actions'
        self.config = {'reply_behavior': {'native_jenkins_jobs': [JOB]}, 'connections': {'aws_profile': 'fixture-profile'},
                       'jenkins': {'url': BASE}}
        self.http = FakeJenkins()
        self.aws_calls = []
        self.aws_result = {'events': [], 'nextToken': 'PRIVATE_PAGINATION_VALUE'}

    def aws(self, arguments):
        self.aws_calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, json.dumps(self.aws_result).encode(), b'')

    def service(self, **options):
        return workflows.ServiceWorkflows(self.config, self.private, http=self.http, aws_runner=self.aws,
            credentials=lambda: dict(ACCOUNT), admission=options.pop('admission', lambda: None), clock=lambda: NOW, **options)

    def session(self, request='message-1'):
        return action_state.ActionSession(self.private, request)

    def test_contract_names_and_service_vectors_are_present(self):
        contract = json.loads((ROOT / 'apps/teams-assistant/workflow-requirements.contract.json').read_text())
        self.assertEqual(hashlib.sha256((ROOT / 'apps/teams-assistant/workflow-requirements.contract.json').read_bytes()).hexdigest(),
                         'dbcdf54942be66c2c03bf1a4cda41d30946460d7e97ea398abd9b928a93a8858')
        self.assertEqual(contract['version'], 1)
        self.assertIn('cloudwatch_evidence', {item['id'] for item in contract['vectors']})
        self.assertIn('jenkins_build', {item['id'] for item in contract['vectors']})
        self.assertEqual(set(workflows.SCHEMAS), set(workflows.READ_TOOLS + workflows.WRITE_TOOLS))

    def test_cloudwatch_filter_is_typed_cli_input_not_command_arguments(self):
        pattern = '"an error" $(not-a-command)'
        sources, metadata = self.service().cloudwatch_logs('us-east-1', '/staging/app', (NOW-60)*1000, NOW*1000, pattern)
        command = self.aws_calls[0]
        self.assertEqual(command[:3], ['aws', 'logs', 'filter-log-events'])
        self.assertEqual(command[command.index('--profile')+1], 'fixture-profile')
        payload = json.loads(command[-1])
        self.assertEqual(payload['filterPattern'], pattern)
        self.assertTrue(metadata['availability']['cloudwatch']['partial'])
        self.assertNotIn('PRIVATE_PAGINATION_VALUE', sources[0].text)

    def test_cloudwatch_regions_windows_and_groups_reject_injection_before_cli(self):
        for region, group, start, end in [('us-east-1 --endpoint-url x', '/group', NOW-1, NOW),
            ('us-east-1', '--endpoint-url https://other.example', NOW-1, NOW), ('us-east-1', '/group', 0, NOW*1000),
            ('us-east-1', '/group', NOW*1000, (NOW+3600)*1000)]:
            with self.subTest(region=region, group=group, start=start), self.assertRaises(workflows.ServiceWorkflowError):
                self.service().cloudwatch_logs(region, group, start, end)
        self.assertEqual(self.aws_calls, [])

    def test_cloudwatch_secrets_and_personal_payloads_are_never_returned(self):
        self.aws_result = {'events': [{'timestamp': NOW*1000-1000, 'message': 'authorization: Bearer PRIVATE_SECRET_VALUE_123456789'},
            {'timestamp': NOW*1000-500, 'message': 'email: private@example.test'},  # ai-department-allow: email
            {'timestamp': NOW*1000-100, 'message': 'Application raised an unavailable dependency'}]}
        sources, _ = self.service().cloudwatch_logs('us-east-1', '/group', (NOW-60)*1000, NOW*1000)
        wire = sources[0].text
        self.assertNotIn('PRIVATE_SECRET', wire)
        self.assertNotIn('private@example.test', wire)  # ai-department-allow: email
        self.assertIn('unavailable dependency', wire)

    def test_cloudwatch_empty_paginated_page_is_explicitly_partial(self):
        sources, _ = self.service().cloudwatch_logs('eu-west-1', '/group', (NOW-60)*1000, NOW*1000)
        value = json.loads(sources[0].text)
        self.assertEqual(value['events'], [])
        self.assertTrue(value['partial'])
        self.assertEqual(value['region'], 'eu-west-1')
        self.assertEqual(value['start_ms'], (NOW-60)*1000)

    def test_readonly_cloudwatch_expiry_is_redacted_and_does_not_attempt_login(self):
        service = self.service(admission=None)
        service.aws_runner = lambda args: subprocess.CompletedProcess(args, 1, b'', b'ExpiredToken: PRIVATE_ERROR_CANARY')
        with self.assertRaises(workflows.ServiceWorkflowError) as caught:
            service.cloudwatch_groups('us-east-1')
        self.assertEqual(caught.exception.state, 'auth_required')
        self.assertNotIn('PRIVATE_ERROR_CANARY', str(caught.exception))

    def test_expired_cloudwatch_session_renews_once_then_retries_the_identical_read(self):
        service = self.service()
        observed = []
        def runner(arguments):
            observed.append(list(arguments))
            return subprocess.CompletedProcess(arguments, 1, b'', b'ExpiredToken') if len(observed) == 1 else \
                subprocess.CompletedProcess(arguments, 0, b'{"logGroups":[]}', b'')
        service.aws_runner = runner
        with patch('teams_assistant.work_auth.AwsSessionConsent') as consent, patch.object(workflows, 'ConnectionDoctor') as doctor:
            doctor.return_value.ensure.return_value = {'connections': [{'state': 'reconnected'}]}
            service.cloudwatch_groups('us-east-1')
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0], observed[1])
        doctor.return_value.ensure.assert_called_once_with(['cloudwatch'])
        self.assertEqual(consent.call_args.args[0], 'fixture-profile')

    def test_cloudwatch_access_denied_does_not_launch_an_unrelated_login(self):
        service = self.service()
        service.aws_runner = lambda args: subprocess.CompletedProcess(args, 1, b'', b'AccessDenied: PRIVATE_ERROR_CANARY')
        with patch.object(workflows, 'ConnectionDoctor') as doctor, self.assertRaises(workflows.ServiceWorkflowError) as caught:
            service.cloudwatch_groups('us-east-1')
        doctor.assert_not_called()
        self.assertEqual(caught.exception.state, 'permissions_required')
        self.assertNotIn('PRIVATE_ERROR_CANARY', str(caught.exception))

    def test_cloudwatch_repeated_expiry_never_loops_renewal(self):
        service = self.service()
        service.aws_runner = lambda args: subprocess.CompletedProcess(args, 1, b'', b'ExpiredToken')
        with patch('teams_assistant.work_auth.AwsSessionConsent'), patch.object(workflows, 'ConnectionDoctor') as doctor:
            doctor.return_value.ensure.return_value = {'connections': [{'state': 'reconnected'}]}
            with self.assertRaises(workflows.ServiceWorkflowError) as caught:
                service.cloudwatch_groups('us-east-1')
        doctor.return_value.ensure.assert_called_once()
        self.assertEqual(caught.exception.state, 'auth_required')

    def test_cloudwatch_profile_uses_existing_mcp_definition_without_new_configuration(self):
        self.config['connections'] = {}
        self.aws_result = {'logGroups': [{'logGroupName': '/app/staging'}]}
        with patch.object(workflows, 'mcp_server_definition', return_value={'aws_profile': 'saved-profile'}):
            sources, _ = self.service().cloudwatch_groups('us-west-2', '/app')
        self.assertIn('saved-profile', self.aws_calls[0])
        self.assertEqual(json.loads(sources[0].text)['groups'], ['/app/staging'])

    def test_cloudwatch_oversized_or_out_of_window_data_is_not_evidence(self):
        service = self.service()
        service.aws_runner = lambda args: subprocess.CompletedProcess(args, 0, b'x'*(workflows.MAX_BYTES+1), b'')
        with self.assertRaises(workflows.ServiceWorkflowError):
            service.cloudwatch_groups('us-east-1')
        self.aws_result = {'events': [{'timestamp': (NOW-3600)*1000, 'message': 'old'}]}
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().cloudwatch_logs('us-east-1', '/group', (NOW-60)*1000, NOW*1000)

    def test_account_process_streams_are_bounded_and_closed(self):
        result = workflows._aws_run([sys.executable, '-c', 'import sys; print("{}"); sys.stderr.write("fixed diagnostic")'])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {})
        with self.assertRaises(workflows.ServiceWorkflowError):
            workflows._aws_run([sys.executable, '-c', 'import sys; sys.stdout.write("x" * 1100000)'])

    def test_jenkins_job_reads_parameter_definitions_without_writes(self):
        self.http.job['property'][0]['parameterDefinitions'].append({'name': 'PASSWORD', 'type': 'PasswordParameterDefinition',
            'defaultParameterValue': {'value': 'PRIVATE_PASSWORD_CANARY'}})
        sources, _ = self.service().jenkins_job(JOB)
        self.assertIn('BRANCH', sources[0].text)
        self.assertNotIn('PRIVATE_PASSWORD_CANARY', sources[0].text)
        self.assertTrue(all(method == 'GET' for method, _, _ in self.http.calls))

    def test_jenkins_reads_use_account_permission_without_inheriting_write_scope(self):
        self.config['reply_behavior']['native_jenkins_jobs'] = ['another/job']
        sources, _ = self.service().jenkins_job(JOB)
        self.assertEqual(json.loads(sources[0].text)['job'], JOB)
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=self.session(), attribution='Requested by Test User')
        self.assertTrue(all(method == 'GET' for method, _, _ in self.http.calls))

    def test_credential_named_string_metadata_is_withheld_on_the_complete_read_wire(self):
        from teams_assistant.readonly_research import ReadGateway
        self.http.job['property'][0]['parameterDefinitions'] += [
            {'name': 'PASSWORD', 'type': 'StringParameterDefinition', 'choices': ['simple-default', 'other-simple'],
             'defaultParameterValue': {'value': 'simple-default'}},
            {'name': 'SERVICE_API_KEY', 'type': 'StringParameterDefinition', 'choices': ['weak-key'],
             'defaultParameterValue': {'value': 'weak-key'}}]
        gateway = ReadGateway(SimpleNamespace(activity=SimpleNamespace(config=self.config), action_state=self.private), 30)
        gateway.server._services = self.service()
        wire = json.dumps(gateway.call('read_jenkins_job', {'job': JOB}))
        retained = json.dumps([source.text for source in gateway.sources])
        self.assertIn('PASSWORD', wire)
        for literal in ('simple-default', 'other-simple', 'weak-key'):
            self.assertNotIn(literal, wire)
            self.assertNotIn(literal, retained)
        self.assertFalse(any(method == 'POST' for method, _, _ in self.http.calls))

    def test_protected_defaults_stay_server_side_and_keep_receipt_identity(self):
        definitions = self.http.job['property'][0]['parameterDefinitions']
        definitions += [
            {'name': 'PASSWORD', 'type': 'StringParameterDefinition', 'choices': ['simple-default', 'other-simple'],
             'defaultParameterValue': {'value': 'simple-default'}},
            {'name': 'ACCOUNT_VALUE', 'type': 'StringParameterDefinition',
             'defaultParameterValue': {'value': 'ghp_' + 'A' * 36}},
            {'name': 'LEGACY_SECRET', 'type': 'PasswordParameterDefinition',
             'defaultParameterValue': {'value': 'existing-password'}},
            {'name': 'cause', 'type': 'PasswordParameterDefinition',
             'defaultParameterValue': {'value': 'existing-cause-default'}}]
        session = self.session()
        first = self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        repeated = self.service().start_jenkins_build(JOB, {'BRANCH': 'a', 'ENV': 'stage2'}, session=session,
                                                     attribution='Requested by Test User')
        self.assertEqual(first, repeated)
        posts = [options['body'].decode() for method, _, options in self.http.calls if method == 'POST']
        self.assertEqual(len(posts), 1)
        form = parse_qs(posts[0], keep_blank_values=True)
        self.assertEqual(form['BRANCH'], ['a'])
        self.assertEqual(form['ENV'], ['stage2'])
        for name in ('PASSWORD', 'ACCOUNT_VALUE', 'LEGACY_SECRET', 'cause'):
            self.assertNotIn(name, form)
        for literal in ('simple-default', 'other-simple', 'existing-password', 'ghp_', '[withheld]', '[protected content withheld]'):
            self.assertNotIn(literal, posts[0])
            self.assertNotIn(literal, first.text)
        definitions[2]['defaultParameterValue']['value'] = 'changed-default'
        with self.assertRaisesRegex(workflows.ServiceWorkflowError, 'definitions changed'):
            self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.http.calls), 1)

    def test_display_mask_cannot_be_posted_as_a_supplied_parameter(self):
        for index, marker in enumerate(('[withheld]', '[protected content withheld]')):
            with self.assertRaises(workflows.ServiceWorkflowError):
                self.service().start_jenkins_build(JOB, {'BRANCH': marker}, session=self.session('mask-' + str(index)),
                                                  attribution='Requested by Test User')
        self.assertFalse(any(method == 'POST' for method, _, _ in self.http.calls))

    def test_nonsensitive_parameter_normalization_is_retained_before_opaque_identity(self):
        service = self.service()
        _, _, private = service._jenkins_job(JOB)
        effective, canonical = service._effective_parameters(private['parameters'], {'BRANCH': 'a'})
        prior_definitions = [
            {'name': 'BRANCH', 'type': 'StringParameterDefinition', 'choices': [], 'default': '',
             'has_default': True, 'required': False, 'min_value': None, 'max_value': None},
            {'name': 'ENV', 'type': 'ChoiceParameterDefinition', 'choices': ['stage1', 'stage2'], 'default': 'stage2',
             'has_default': True, 'required': False, 'min_value': None, 'max_value': None}]
        self.assertEqual(canonical, prior_definitions)
        self.assertEqual(effective, {'BRANCH': 'a', 'ENV': 'stage2'})

    def test_opaque_annotation_redirect_is_resolved_only_by_exact_get_without_repost(self):
        from teams_assistant.work_browser_transport import JenkinsBrowserTransport
        service, session = self.service(), self.session()
        queued = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Original User')
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        calls = []
        http = self.http
        class Browser:
            def __enter__(inner): return inner
            def __exit__(inner, *_args): pass
            def evidence(inner): return {'driver_cleanup_confirmed': True, 'owned_targets_remaining': 0}
            def rpc(inner, method, params, **options):
                calls.append(params['method'])
                if params['method'] == 'PREPARE':
                    value = {'status': 204, 'effect_state': 'none', 'body_base64': ''}
                else:
                    self.assertEqual(params['method'], 'POST')
                    http.build['description'] = parse_qs(params['body'])['description'][0]
                    value = {'status': 0, 'effect_state': 'unknown', 'body_base64': '', 'annotation_readback_required': True}
                return {'structuredContent': {'jenkins_response': value}}
        adapter = JenkinsBrowserTransport(admission=lambda: None, factory=Browser)
        def transport(method, url, **options):
            if url.endswith('/submitDescription'):
                options['headers'] = {key: value for key, value in options['headers'].items() if key != 'Authorization'}
                return adapter(method, JENKINS_ORIGIN + url[len(BASE):], **options)
            return http(method, url, **options)
        service.http = transport
        receipt = service.annotate_jenkins_build(JOB, 42, session=session)
        self.assertEqual(json.loads(receipt.text)['verified'], 'remote_requester_provenance')
        self.assertIn(queued, session.receipts)
        self.assertEqual(session.status()['held'], 0)
        service.annotate_jenkins_build(JOB, 42, session=session)
        self.assertEqual(calls, ['PREPARE', 'POST'])

    def test_opaque_annotation_without_exact_readback_retains_unknown_and_does_not_repost(self):
        for index, outcome in enumerate(('ignored', 'read-failed', 'wrong-build')):
            with self.subTest(outcome=outcome):
                http = FakeJenkins()
                service = self.service()
                service.http = http
                session = self.session('annotation-readback-' + str(index))
                queued = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Original User')
                http.queue['executable'] = {'number': 7, 'url': http.build['url']}
                posts = []
                def transport(method, url, **options):
                    if url.endswith('/submitDescription'):
                        posts.append(url)
                        if outcome != 'ignored':
                            http.build['description'] = parse_qs(options['body'].decode())['description'][0]
                        return 0, {'x-jenkins-annotation-readback': 'required'}, b''
                    if posts and outcome == 'read-failed':
                        raise TimeoutError('private readback failure')
                    if posts and outcome == 'wrong-build':
                        http.build['number'] = 8
                    return http(method, url, **options)
                service.http = transport
                with self.assertRaises(workflows.ServiceWorkflowError) as caught:
                    service.annotate_jenkins_build(JOB, 42, session=session)
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(session.status()['held'], 1)
                self.assertIn(queued, session.receipts)
                with self.assertRaises(workflows.ServiceWorkflowError):
                    service.annotate_jenkins_build(JOB, 42, session=session)
                self.assertEqual(len(posts), 1)

    def test_empty_jenkins_write_scope_uses_named_account_visible_buildable_job(self):
        self.config['reply_behavior']['native_jenkins_jobs'] = []
        source = self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=self.session(), attribution='Requested by Test User')
        self.assertEqual(json.loads(source.text)['queue_id'], 42)

    def test_missing_jenkins_api_token_uses_existing_fixed_browser_session(self):
        self.config['jenkins']['url'] = JENKINS_ORIGIN
        self.http.location = JENKINS_ORIGIN + '/queue/item/42/'
        service = self.service()
        service.credentials = lambda: {}
        with patch('teams_assistant.work_browser_transport.JenkinsBrowserTransport', return_value=self.http) as adapter:
            source = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=self.session(), attribution='Requested by Test User')
        self.assertEqual(json.loads(source.text)['queue_id'], 42)
        self.assertTrue(adapter.called)
        self.assertTrue(all('Authorization' not in options['headers'] for _, _, options in self.http.calls))
        self.assertTrue(all(url.startswith(JENKINS_ORIGIN + '/') for _, url, _ in self.http.calls))

    def test_browser_preflight_refusal_is_definite_and_unknown_post_never_replays(self):
        self.config['jenkins']['url'] = JENKINS_ORIGIN
        service = self.service()
        service.credentials = lambda: {}
        for effect in ('none', 'unknown'):
            session = self.session('browser-' + effect)
            calls = []
            def adapter(method, url, **options):
                calls.append(method)
                if method == 'POST':
                    raise WorkBrowserError('Fixed operation failure.', effect_state=effect)
                return self.http(method, url, **options)
            with patch('teams_assistant.work_browser_transport.JenkinsBrowserTransport', return_value=adapter):
                with self.assertRaises(workflows.ServiceWorkflowError) as caught:
                    service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
                self.assertEqual(caught.exception.uncertain, effect == 'unknown')
                with self.assertRaises(workflows.ServiceWorkflowError):
                    service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
            self.assertEqual(calls.count('POST'), 1)
            self.assertEqual(session.status()['held'], 1 if effect == 'unknown' else 0)

    def test_confirmed_queue_survives_cleanup_uncertainty_without_retrigger(self):
        service = self.service()
        def transport(method, url, **options):
            status, headers, raw = self.http(method, url, **options)
            if method == 'POST':
                headers['x-owned-cleanup-confirmed'] = 'false'
            return status, headers, raw
        service.http = transport
        session = self.session()
        sources, metadata = service.call('start_jenkins_build', {'job': JOB, 'params': {'BRANCH': 'a'}},
                                        action_session=session, requester=Requester('Test User'))
        receipt = json.loads(sources[0].text)
        self.assertEqual(receipt['queue_id'], 42)
        self.assertFalse(receipt['cleanup_confirmed'])
        self.assertIn('cleanup is unconfirmed', metadata['limitations'][0])
        repeated = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        self.assertEqual(repeated, sources[0])
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.http.calls), 1)

    def test_jenkins_queue_receipt_is_durable_and_repeated_request_never_posts_twice(self):
        session, service = self.session(), self.service()
        first = service.start_jenkins_build(JOB, {'BRANCH': 'feature/example'}, session=session, attribution='Requested by Test User')
        second = self.service().start_jenkins_build(JOB, {'BRANCH': 'feature/example'}, session=session, attribution='Requested by Test User')
        self.assertEqual(first, second)
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.http.calls), 1)
        self.assertEqual(action_state.completed_receipts(self.private, 'message-1'), [first])
        self.assertEqual(session.status()['pending'], 0)
        self.assertEqual(json.loads(first.text)['verified'], 'queue_accepted')
        self.assertNotIn('feature/example', first.text)
        self.assertNotIn(ACCOUNT['JENKINS_API_TOKEN'], first.text)

    def test_boolean_and_numeric_parameters_follow_authoritative_types_before_post(self):
        self.http.job['property'][0]['parameterDefinitions'] += [
            {'name': 'RUN_DEPLOY', 'type': 'BooleanParameterDefinition', 'defaultParameterValue': {'value': False}},
            {'name': 'RETRIES', 'type': 'IntegerParameterDefinition', 'minValue': 0, 'maxValue': 5,
             'defaultParameterValue': {'value': 1}}]
        for index, params in enumerate(({'RUN_DEPLOY': 2}, {'RUN_DEPLOY': 'yes'}, {'RETRIES': '1.5'}, {'RETRIES': 'NaN'}, {'RETRIES': 6})):
            with self.subTest(params=params), self.assertRaises(workflows.ServiceWorkflowError):
                self.service().start_jenkins_build(JOB, {'BRANCH': 'a', **params}, session=self.session('typed-' + str(index)),
                                                  attribution='Requested by Test User')
        self.assertFalse(any(method == 'POST' for method, _, _ in self.http.calls))
        self.service().start_jenkins_build(JOB, {'BRANCH': 'a', 'RUN_DEPLOY': True, 'RETRIES': '03'},
                                         session=self.session('typed-valid'), attribution='Requested by Test User')
        post = next(options for method, _, options in self.http.calls if method == 'POST')
        self.assertEqual(parse_qs(post['body'].decode())['RUN_DEPLOY'], ['true'])
        self.assertEqual(parse_qs(post['body'].decode())['RETRIES'], ['3'])

    def test_effective_defaults_and_equivalent_types_share_one_durable_identity(self):
        self.http.job['property'][0]['parameterDefinitions'].append(
            {'name': 'RUN_DEPLOY', 'type': 'BooleanParameterDefinition', 'defaultParameterValue': {'value': False}})
        session = self.session()
        first = self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        # The build can have left the remote queue; local identity is authoritative.
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        second = self.service().start_jenkins_build(JOB, {'BRANCH': 'a', 'ENV': 'stage2', 'RUN_DEPLOY': 'FALSE'},
                                                  session=session, attribution='Requested by Test User')
        self.assertEqual(first, second)
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.http.calls), 1)
        distinct = self.service().start_jenkins_build(JOB, {'BRANCH': 'b', 'RUN_DEPLOY': False},
                                                     session=session, attribution='Requested by Test User')
        self.assertNotEqual(first.id, distinct.id)
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.http.calls), 2)

    def test_changed_defaults_reconcile_existing_queue_without_triggering_again(self):
        session = self.session()
        self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        self.http.job['property'][0]['parameterDefinitions'][1]['defaultParameterValue']['value'] = 'stage1'
        with self.assertRaisesRegex(workflows.ServiceWorkflowError, 'definitions changed'):
            self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.http.calls), 1)

    def test_remote_cause_is_trusted_and_annotation_uses_original_queued_requester(self):
        session, service = self.session(), self.service()
        original = 'Requested by Original User via Teams (https://teams.microsoft.com/l/message/fixture/1)'
        queued = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution=original)
        form = parse_qs(next(options['body'].decode() for method, _, options in self.http.calls if method == 'POST'))
        self.assertEqual(form['cause'], [original])
        self.assertEqual(json.loads(queued.text)['requester_provenance'], 'pending')
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        self.http.build['description'] = 'Existing pipeline notes'
        sources, _ = service.call('annotate_jenkins_build', {'job': JOB, 'queue_id': 42}, action_session=session,
                                  requester=Requester('Different follow-up User'))
        self.assertIn(original, self.http.build['description'])
        self.assertTrue(self.http.build['description'].startswith('Existing pipeline notes\n'))
        self.assertNotIn('Different follow-up User', self.http.build['description'])
        self.assertEqual(json.loads(sources[0].text)['verified'], 'remote_requester_provenance')
        annotation_posts = sum(url.endswith('/submitDescription') for method, url, _ in self.http.calls if method == 'POST')
        service.annotate_jenkins_build(JOB, 42, session=session)
        self.assertEqual(sum(url.endswith('/submitDescription') for method, url, _ in self.http.calls if method == 'POST'), annotation_posts)
        self.assertEqual(sum('/build' in url for method, url, _ in self.http.calls if method == 'POST'), 1)

    def test_unknown_metadata_write_preserves_queue_receipt_and_never_retriggers_build(self):
        session, service = self.session(), self.service()
        queued = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Original User')
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        original = self.http
        def lost(method, url, **options):
            if url.endswith('/submitDescription'):
                raise TimeoutError('private metadata error')
            return original(method, url, **options)
        service.http = lost
        with self.assertRaises(workflows.ServiceWorkflowError) as caught:
            service.annotate_jenkins_build(JOB, 42, session=session)
        self.assertTrue(caught.exception.uncertain)
        self.assertIn(queued, session.receipts)
        self.assertEqual(session.status()['held'], 1)
        with self.assertRaises(workflows.ServiceWorkflowError):
            service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Original User')
        self.assertEqual(sum('/build' in url for method, url, _ in self.http.calls if method == 'POST'), 1)

    def test_ignored_annotation_write_cannot_claim_verified_requester(self):
        service, session = self.service(), self.session()
        queued = service.start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Original User')
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        original = self.http
        def ignored(method, url, **options):
            return (200, {}, b'') if url.endswith('/submitDescription') else original(method, url, **options)
        service.http = ignored
        with self.assertRaisesRegex(workflows.ServiceWorkflowError, 'exact readback'):
            service.annotate_jenkins_build(JOB, 42, session=session)
        self.assertEqual(session.receipts, [queued])
        self.assertEqual(session.status()['held'], 1)

    def test_read_gateway_uses_existing_browser_with_no_action_session_or_renewal(self):
        from teams_assistant.readonly_research import ReadGateway, ReadOnlyError
        self.config['jenkins'] = {'url': JENKINS_ORIGIN}
        earlier = self.session('earlier-unknown-action')
        ordinal = earlier.begin('jenkins', {'target': 'a' * 64})
        earlier.hold(ordinal, reason='jenkins_build: earlier pipeline outcome is unknown')
        database = self.private / 'actions.sqlite3'
        original_database = hashlib.sha256(database.read_bytes()).hexdigest()
        knowledge = SimpleNamespace(activity=SimpleNamespace(config=self.config), action_state=self.private)
        gateway = ReadGateway(knowledge, 30)
        read_checks, http_calls = [], []
        class FixedReadAdapter:
            def __init__(inner, *, admission, read_admission):
                inner.read_admission = read_admission
            def __call__(inner, method, url, **options):
                self.assertEqual(method, 'GET')
                inner.read_admission()
                read_checks.append(True)
                http_calls.append(method)
                return self.http(method, url, **options)
        with patch('teams_assistant.work_browser_transport.JenkinsBrowserTransport', FixedReadAdapter), \
             patch('teams_assistant.native_delivery.read_credential_values', return_value={}), \
             patch.dict('os.environ', {}, clear=True), \
             patch.object(action_state, 'ActionSession', side_effect=AssertionError('No action session')), \
             patch.object(workflows, 'ConnectionDoctor', side_effect=AssertionError('No account renewal')):
            result = gateway.call('read_jenkins_job', {'job': JOB})
            self.assertFalse(result['isError'])
            self.assertEqual(len(read_checks), 1)
            self.assertIsNone(gateway.server.action_session)
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), original_database)
            for tool, args in (('start_jenkins_build', {'job': JOB, 'params': {}}),
                               ('annotate_jenkins_build', {'job': JOB, 'queue_id': 42})):
                with self.assertRaises(ReadOnlyError):
                    gateway.call(tool, args)
            gateway.server._started -= 31
            with self.assertRaises(ReadOnlyError):
                gateway.call('read_jenkins_job', {'job': JOB})
        self.assertEqual(http_calls, ['GET'])

    def test_actual_browser_adapter_uses_only_read_admission_for_gateway_get(self):
        from teams_assistant.readonly_research import ReadGateway
        self.config['jenkins'] = {'url': JENKINS_ORIGIN}
        gateway = ReadGateway(SimpleNamespace(activity=SimpleNamespace(config=self.config), action_state=self.private), 30)
        observed = []
        class Browser:
            def __enter__(inner):
                return inner
            def __exit__(inner, *_args):
                pass
            def rpc(inner, method, params, **options):
                observed.append((method, params['method']))
                self.assertEqual((method, params['method']), ('jenkins_api', 'GET'))
                return {'structuredContent': {'jenkins_response': {'status': 200, 'effect_state': 'none',
                    'body_base64': base64.b64encode(json.dumps(self.http.job).encode()).decode()}}}
            def evidence(inner):
                return {'driver_cleanup_confirmed': True, 'owned_targets_remaining': 0}
        with patch('teams_assistant.work_browser_transport.ChromeMCP', return_value=Browser()), \
             patch('teams_assistant.native_delivery.read_credential_values', return_value={}), \
             patch.dict('os.environ', {}, clear=True), \
             patch.object(gateway.server, '_require_actions', side_effect=AssertionError('No action admission')):
            result = gateway.call('read_jenkins_job', {'job': JOB})
        self.assertFalse(result['isError'])
        self.assertEqual(observed, [('jenkins_api', 'GET')])
        self.assertIsNone(gateway.server.action_session)

    def test_jenkins_unknown_post_is_held_and_cannot_trigger_again(self):
        session, service = self.session(), self.service()
        original = self.http
        def failing(method, url, **options):
            if method == 'POST':
                raise TimeoutError('PRIVATE_TRANSPORT_CANARY')
            return original(method, url, **options)
        service.http = failing
        with self.assertRaises(workflows.ServiceWorkflowError) as caught:
            service.start_jenkins_build(JOB, {'BRANCH': 'feature/a'}, session=session, attribution='Requested by Test User')
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn('PRIVATE_TRANSPORT_CANARY', str(caught.exception))
        self.assertEqual(session.status()['held'], 1)
        self.assertFalse(self.session().active)
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().start_jenkins_build(JOB, {'BRANCH': 'feature/a'}, session=session, attribution='Requested by Test User')

    def test_missing_or_foreign_queue_location_preserves_unknown_outcome(self):
        for index, location in enumerate(('', 'https://attacker.example/queue/item/42/', BASE+'/queue/item/42/?token=private')):
            self.http.location = location
            session = self.session('location-' + str(index))
            with self.assertRaises(workflows.ServiceWorkflowError) as caught:
                self.service().start_jenkins_build(JOB, {'BRANCH': 'feature/a'}, session=session, attribution='Requested by Test User')
            self.assertTrue(caught.exception.uncertain)
            self.assertEqual(session.status()['held'], 1)

    def test_invalid_parameters_and_disabled_job_do_not_post(self):
        for params in ({'OTHER': 'bad'}, {'BRANCH': 'a', 'ENV': 'prod'}):
            with self.subTest(params=params), self.assertRaises(workflows.ServiceWorkflowError):
                self.service().start_jenkins_build(JOB, params, session=self.session('params-' + str(params)), attribution='Requested by Test User')
        self.http.job['buildable'] = False
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=self.session('disabled'), attribution='Requested by Test User')
        self.assertTrue(all(method == 'GET' for method, _, _ in self.http.calls))

    def test_optional_empty_defaults_do_not_create_an_unnecessary_followup(self):
        self.http.job['property'][0]['parameterDefinitions'].append({'name': 'OPTIONAL_NOTE', 'type': 'StringParameterDefinition',
                                                                   'defaultParameterValue': {'value': ''}})
        source = self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=self.session(), attribution='Requested by Test User')
        self.assertEqual(json.loads(source.text)['queue_id'], 42)

    def test_write_requires_current_admission_and_respects_zero_cap(self):
        self.config['reply_behavior']['native_delivery_caps'] = {'jenkins_build': 0}
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=self.session(), attribution='Requested by Test User')
        self.assertFalse(any(method == 'POST' for method, _, _ in self.http.calls))
        self.config['reply_behavior'].pop('native_delivery_caps')
        with self.assertRaises(PermissionError):
            self.service(admission=lambda: (_ for _ in ()).throw(PermissionError())).start_jenkins_build(
                JOB, {'BRANCH': 'a'}, session=self.session('admission'), attribution='Requested by Test User')
        self.assertTrue(all(method == 'GET' for method, _, _ in self.http.calls))

    def test_queue_and_build_identity_are_verified_without_trigger(self):
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        sources, _ = self.service().jenkins_status(JOB, queue_id=42)
        self.assertEqual(json.loads(sources[0].text)['status'], 'SUCCESS')
        self.assertTrue(json.loads(sources[0].text)['successful'])
        self.http.queue['id'] = 43
        self.http.queue['task']['fullName'] = 'other-job'
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().jenkins_status(JOB, queue_id=43)
        self.assertTrue(all(method == 'GET' for method, _, _ in self.http.calls))

    def test_resolved_build_survives_restart_and_queue_expiry_without_changing_acceptance(self):
        session = self.session()
        queued = self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        self.http.queue['executable'] = {'number': 7, 'url': self.http.build['url']}
        self.service().jenkins_status(JOB, queue_id=42)
        self.http.calls.clear()
        self.http.queue = {'id': 42, 'task': {'fullName': 'expired-or-replaced'}}
        sources, _ = self.service().jenkins_status(JOB, queue_id=42)
        self.assertEqual(json.loads(sources[0].text)['build_number'], 7)
        self.assertFalse(any('/queue/' in url for _, url, _ in self.http.calls))
        self.assertTrue(all(method == 'GET' for method, _, _ in self.http.calls))
        self.assertEqual(session.receipts, [queued])
        self.assertEqual(json.loads(queued.text)['status'], 'queued')
        self.assertEqual(action_state.jenkins_resolution(self.private, BASE, JOB, 42), 7)

    def test_observed_queue_binding_is_idempotent_and_rejects_mismatch(self):
        action_state.record_jenkins_resolution(self.private, BASE, JOB, 42, 7)
        action_state.record_jenkins_resolution(self.private, BASE, JOB, 42, 7)
        with self.assertRaises(action_state.ActionStateError):
            action_state.record_jenkins_resolution(self.private, BASE, JOB, 42, 8)
        with self.assertRaises(action_state.ActionStateError):
            action_state.jenkins_resolution(self.private, BASE, 'another/job', 42)

    def test_queued_and_running_are_never_success(self):
        sources, _ = self.service().jenkins_status(JOB, queue_id=42)
        self.assertEqual(json.loads(sources[0].text)['status'], 'queued')
        self.http.build.update({'building': True, 'result': None})
        sources, _ = self.service().jenkins_status(JOB, build_number=7)
        value = json.loads(sources[0].text)
        self.assertEqual(value['status'], 'running')
        self.assertFalse(value['successful'])

    def test_invalid_queue_receipt_cannot_enter_existing_ledger(self):
        session = self.session()
        receipt = self.service().start_jenkins_build(JOB, {'BRANCH': 'a'}, session=session, attribution='Requested by Test User')
        value = json.loads(receipt.text)
        value['queue_id'] = 99
        invalid = workflows.Source(receipt.id, receipt.title, json.dumps(value), receipt.url, receipt.origin)
        with self.assertRaises(action_state.ActionStateError):
            action_state._receipt(invalid)

    def test_parent_credentials_share_existing_key_value_parser(self):
        path = Path(self.temporary.name) / 'account.txt'
        path.write_bytes(b'ATLASSIAN_EMAIL=fixture@example.test\r\nATLASSIAN_TOKEN=fixture-jira\r\nBITBUCKET_ACCESS_TOKEN=fixture-bitbucket\r\nJENKINS_USER=fixture-user\r\nJENKINS_API_TOKEN=synthetic-api-value\r\n')  # ai-department-allow: email
        self.assertEqual(read_delivery_credentials(path)['jira_token'], 'fixture-jira')
        self.config['jenkins']['credential_file'] = str(path)
        service = workflows.ServiceWorkflows(self.config, self.private, http=self.http)
        with patch.dict('os.environ', {}, clear=True):
            sources, _ = service.jenkins_job(JOB)
        self.assertNotIn('synthetic-api-value', sources[0].text)

    def test_native_delivery_delegates_to_the_same_receipted_build(self):
        session = self.session()
        service = self.service()
        broker = DeliveryBroker(self.private, self.config['reply_behavior'])
        with patch.object(workflows, 'ServiceWorkflows', return_value=service):
            receipt = broker.jenkins_build({'kind': 'jenkins_build', 'job': JOB, 'params': {'BRANCH': 'a'}},
                attribution='Requested by Test User', session=session, admission=lambda: None, config=self.config)
        self.assertEqual(receipt['queue_id'], 42)
        self.assertEqual(receipt['status'], 'queued')

    def test_tool_write_binds_original_requester(self):
        sources, _ = self.service().call('start_jenkins_build', {'job': JOB, 'params': {'BRANCH': 'a'}},
            action_session=self.session(), requester=Requester('Test User'))
        self.assertIn('Test User', json.loads(sources[0].text)['attribution'])
        with self.assertRaises(workflows.ServiceWorkflowError):
            self.service().call('start_jenkins_build', {'job': JOB, 'params': {'BRANCH': 'a'}}, action_session=self.session('other'))


if __name__ == '__main__':
    unittest.main()
