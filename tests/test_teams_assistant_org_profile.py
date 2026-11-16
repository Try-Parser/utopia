"""Organization profile: validation, exact allowlists built from it, and no organization value hard-coded in code."""
import copy
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import org_profile
from teams_assistant.org_profile import EMPTY, OrganizationProfile, OrganizationProfileError

ROOT = Path(__file__).resolve().parents[1]


def profile_with(change):
    config = copy.deepcopy(example_organization.CONFIG)
    change(config)
    return OrganizationProfile.from_config(config)


class ValidationTests(unittest.TestCase):
    def test_example_profile_assembles_every_section(self):
        profile = example_organization.PROFILE
        self.assertEqual(profile.atlassian_site, 'https://example.atlassian.net')
        self.assertEqual(profile.bitbucket_workspace, 'example-org')
        self.assertEqual(profile.jenkins_origin, 'https://ci.example.test')
        self.assertEqual(profile.console_hosts, frozenset({'console.example.test'}))
        self.assertEqual(profile.auth_host, 'api.example.test')
        self.assertEqual(profile.account_kinds(), ('web', 'aws'))
        self.assertEqual(profile.bot_server_name('example-mcp'), 'example-mcp-bot')
        self.assertEqual(profile.bot_server_name('cloudwatch'), 'cloudwatch-bot')
        self.assertEqual(profile.jira_field('sprint'), 'customfield_10038')
        self.assertEqual(profile.environment_names(), 'local, stage1..stageN, RC or prod')
        self.assertIn(Path.home() / 'Desktop' / 'work-access.txt', profile.credential_files)   # delivery file is always denied

    def test_empty_configuration_is_the_empty_profile(self):
        self.assertEqual(OrganizationProfile.from_config({}), EMPTY)

    def test_malformed_values_fail_closed_and_name_the_field(self):
        cases = {
            'atlassian.bitbucket_workspace': lambda c: c['atlassian'].update(bitbucket_workspace='Example Org'),
            'atlassian.fields': lambda c: c['atlassian']['fields'].update(sprint='sprint; drop'),
            'atlassian.default_team_id': lambda c: c['atlassian'].update(default_team_id='team-1'),
            'atlassian.new_ticket_mentions': lambda c: c['atlassian'].update(new_ticket_mentions=[{'account_id': 'x'}]),
            'atlassian.base_url': lambda c: c['atlassian'].update(base_url='https://example.atlassian.net.evil.test'),
            'jenkins.url': lambda c: c['jenkins'].update(url='http://ci.example.test'),
            'connections.bot_aliases': lambda c: c['connections'].update(bot_aliases={'example-mcp': 'example-mcp'}),
            'organization.hosts.console': lambda c: c['organization']['hosts'].update(console=['*.example.test']),
            'organization.hosts.auth': lambda c: c['organization']['hosts'].update(auth='api.example.test:8443'),
            'organization.environments.staging_host_template': lambda c: c['organization']['environments'].update(
                staging_host_template='example.test.{n}'),
            'organization.environments.staging_prefix': lambda c: c['organization']['environments'].update(staging_prefix='rc'),
            'organization.accounts': lambda c: c['organization']['accounts'].update(
                web={'description': 'Product work', 'connection': 'unconfigured-server'}),
            'organization.owner.credential_files': lambda c: c['organization']['owner'].update(credential_files=['relative/file.txt']),
            'organization': lambda c: c['organization'].update(unexpected=True),
        }
        for field, change in cases.items():
            with self.subTest(field=field), self.assertRaisesRegex(OrganizationProfileError, re.escape(field)):
                profile_with(change)

    def test_staging_template_must_put_its_number_in_the_first_label(self):
        for template in ('stage{n}{n}.example.test', 'stage.example{n}.test', 'stage{n}', 'Stage{n}.example.test'):
            with self.subTest(template=template), self.assertRaises(OrganizationProfileError):
                profile_with(lambda c: c['organization']['environments'].update(staging_host_template=template))

    def test_worker_configuration_validation_rejects_a_malformed_profile(self):
        import teams_reply
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            config = {'client_id': '11111111-1111-4111-8111-111111111111', 'tenant_id': '22222222-2222-4222-8222-222222222222',
                      'send_mode': 'auto', 'provider': 'auto', 'repositories': [{'root': folder, 'name': 'fixture'}],
                      'organization': {'hosts': {'console': ['not a host']}}}
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'organization.hosts.console'):
                teams_reply.load_config(path)
            config['organization'] = example_organization.CONFIG['organization']
            config.update({key: example_organization.CONFIG[key] for key in ('atlassian', 'jenkins', 'connections')})
            path.write_text(json.dumps(config), encoding='utf-8')
            self.assertEqual(teams_reply.load_config(path)['organization']['hosts']['auth'], 'api.example.test')


class SecretRegistryTests(unittest.TestCase):
    """load_config runs secret checks before main installs the profile; the registry must follow the install."""

    def test_profile_credential_file_secret_is_detected_after_load_then_install(self):
        import teams_reply
        from teams_assistant import privacy
        secret = 'Zq7' + 'xV9pL2mN8rT4wY6kB3cD5'   # Synthetic value, split so the repository scan sees no token.
        saved = (privacy._known_windows, privacy._known_sources, privacy._known_signature)
        self.addCleanup(lambda: setattr(privacy, '_known_windows', saved[0]) or setattr(privacy, '_known_sources', saved[1])
                        or setattr(privacy, '_known_signature', saved[2]))
        with tempfile.TemporaryDirectory() as folder, org_profile.installed(EMPTY):
            credentials = Path(folder) / 'owner.env'
            credentials.write_text('WORK_JIRA_TOKEN=' + secret + '\n', encoding='utf-8')
            config = {'client_id': '11111111-1111-4111-8111-111111111111', 'tenant_id': '22222222-2222-4222-8222-222222222222',
                      'send_mode': 'auto', 'provider': 'auto', 'repositories': [{'root': folder, 'name': 'fixture'}],
                      'reply_behavior': {'instructions': 'Keep replies short and friendly.'},
                      'organization': {'owner': {'credential_files': [str(credentials)]}}}
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps(config), encoding='utf-8')
            privacy._known_windows = privacy._known_sources = privacy._known_signature = None
            loaded = teams_reply.load_config(path)          # Loads the registry while only the empty profile is active.
            self.assertIsNotNone(privacy._known_windows)
            self.assertFalse(privacy.contains_known_secret('the token is ' + secret))
            with org_profile.installed(OrganizationProfile.from_config(loaded)):
                self.assertTrue(privacy.contains_known_secret('the token is ' + secret))
                self.assertTrue(privacy.contains_sensitive_material('Here you go: ' + secret[:14]))
                privacy.refresh_known_secrets()
                self.assertTrue(privacy.contains_known_secret(secret))


class ContractTests(unittest.TestCase):
    def test_cli_reports_the_invalid_profile_field_never_the_value(self):
        import io
        from contextlib import redirect_stderr
        import teams_reply
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps({'client_id': '11111111-1111-4111-8111-111111111111',
                                        'tenant_id': '22222222-2222-4222-8222-222222222222', 'send_mode': 'auto', 'provider': 'auto',
                                        'repositories': [{'root': folder, 'name': 'fixture'}],
                                        'organization': {'hosts': {'auth': 'SECRET-HOST-CANARY'}}}), encoding='utf-8')
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(teams_reply.main(['--config', str(path), 'status']), 1)
        self.assertIn('organization.hosts.auth', errors.getvalue())
        self.assertNotIn('SECRET-HOST-CANARY', errors.getvalue())

    def test_jira_schema_offers_only_configured_fields(self):
        from teams_assistant import jira_actions
        schema = jira_actions.SCHEMAS['update_jira_issue']
        offered = jira_actions.configured_schema('update_jira_issue', schema)['properties']['fields']['properties']
        self.assertIn('story_points', offered)
        with org_profile.installed(profile_with(lambda c: c['atlassian'].update(fields={'sprint': 'customfield_10038'}))):
            narrowed = jira_actions.configured_schema('update_jira_issue', schema)['properties']['fields']['properties']
        self.assertEqual(set(narrowed), set(jira_actions.CORE_FIELD_SPECS))
        self.assertIn('story_points', schema['properties']['fields']['properties'])   # The shared schema is never mutated.

    def test_credential_key_names_and_consent_come_from_the_profile(self):
        from teams_assistant import work_auth
        from teams_assistant.native_delivery import read_delivery_credentials
        custom = profile_with(lambda c: c['organization']['owner'].update(credential_keys={
            'email': 'WORK_EMAIL', 'jira_token': 'WORK_JIRA', 'bitbucket_token': 'WORK_BITBUCKET'}))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'work.env'
            path.write_text('WORK_EMAIL=bot@example.test\nWORK_JIRA=jira-value\nWORK_BITBUCKET=bb-value\n', encoding='utf-8')  # ai-department-allow: email
            with org_profile.installed(custom):
                self.assertEqual(read_delivery_credentials(path)['bitbucket_token'], 'bb-value')
        self.assertEqual(work_auth.scope_labels()['mcp:write'], 'Change workspace flows')
        self.assertEqual(work_auth._scope_for_label('Manage tools and knowledge Live Audited Off by default'), 'mcp:tooling')
        with org_profile.installed(EMPTY):
            self.assertEqual(work_auth.scope_labels(), {})
            self.assertIsNone(work_auth._scope_for_label('Change workspace flows'))

    def test_readiness_reports_booleans_and_an_unconfigured_profile(self):
        readiness = example_organization.PROFILE.readiness()
        self.assertTrue(readiness['consent'] and readiness['bitbucket_workspace'] and readiness['staging_environments'])
        self.assertFalse(any(value for value in EMPTY.readiness().values()))
        self.assertNotIn('example', json.dumps(readiness))


class ExactAllowlistTests(unittest.TestCase):
    def test_browser_hosts_are_exact_hosts_and_the_escaped_staging_template(self):
        from teams_assistant.work_browser_policy import WorkBrowserError, approved_url
        for url in ('https://console.example.test/a', 'https://stage1.example.test/', 'https://stage27.example.test/x?y=1'):
            self.assertTrue(approved_url(url), url)
        for url in ('https://console.example.test.evil.test/', 'https://xconsole.example.test/', 'https://stage0.example.test/',
                    'https://stage1xexample.test/', 'https://stage1.example.test.evil.test/', 'https://stage.example.test/',
                    'http://console.example.test/', 'https://console.example.test:8443/'):
            with self.subTest(url=url), self.assertRaises(WorkBrowserError):
                approved_url(url)

    def test_workspace_is_escaped_in_links_receipts_and_write_paths(self):
        from teams_assistant import action_state, bitbucket_actions, capabilities
        dotted = profile_with(lambda c: c['atlassian'].update(bitbucket_workspace='example.org'))
        with org_profile.installed(dotted):
            self.assertTrue(bitbucket_actions.pull_request_url().fullmatch('https://bitbucket.org/example.org/web-api/pull-requests/7'))
            self.assertIsNone(bitbucket_actions.pull_request_url().fullmatch('https://bitbucket.org/exampleXorg/web-api/pull-requests/7'))
            self.assertIsNone(bitbucket_actions.write_path().fullmatch('/repositories/exampleXorg/web-api/pullrequests/7/comments'))
            self.assertIsNone(action_state.bitbucket_url().fullmatch('https://bitbucket.org/exampleXorg/web-api/pull-requests/7'))
            self.assertEqual(capabilities.requested_targets('https://bitbucket.org/exampleXorg/web-api/pull-requests/7')['pull_requests'],
                             set())
        self.assertIsNone(bitbucket_actions.write_path().fullmatch('/repositories/other-org/web-api/pullrequests/7/approve'))
        self.assertTrue(bitbucket_actions.write_path().fullmatch('/repositories/example-org/web-api/pullrequests/7/approve'))

    def test_owner_name_rule_uses_escaped_whole_words(self):
        profile = profile_with(lambda c: c['organization']['owner'].update(display_names=['J.R. Smith'], aliases=[]))
        pattern = profile.owner_name_pattern()
        self.assertTrue(pattern.search('assign to j.r. smith please'))
        self.assertIsNone(pattern.search('assign to JxR. Smith'))
        self.assertIsNone(pattern.search('assign to J.R. Smithers'))
        self.assertIsNone(EMPTY.owner_name_pattern().search('Alex Rivera'))

    def test_scope_handed_to_the_driver_matches_the_profile(self):
        environment = json.loads(example_organization.PROFILE.browser_scope_environment()[org_profile.SCOPE_ENVIRONMENT])
        self.assertEqual(environment, {'console_hosts': ['console.example.test'], 'staging_host_template': 'stage{n}.example.test',
                                       'auth_host': 'api.example.test', 'jenkins_origin': 'https://ci.example.test'})
        pathed = profile_with(lambda c: c['jenkins'].update(url='https://ci.example.test/jenkins'))
        self.assertEqual(pathed.browser_scope()['jenkins_origin'], '')   # The browser transport only drives a root controller.


class AbsentValueTests(unittest.TestCase):
    """Without a profile every organization capability is unavailable; nothing falls back to a built-in value."""

    def test_browser_bitbucket_auth_and_jenkins_refuse(self):
        from teams_assistant.atlassian_actions import AtlassianActionError
        from teams_assistant.bitbucket_actions import pull_request_target
        from teams_assistant.work_browser_policy import WorkBrowserError, approved_url
        from teams_assistant.work_browser_transport import jenkins_request
        with org_profile.installed(EMPTY):
            with self.assertRaises(WorkBrowserError):
                approved_url('https://console.example.test/')
            with self.assertRaises(AtlassianActionError):
                pull_request_target('web-api', 7)
            with self.assertRaises(WorkBrowserError):
                jenkins_request('GET', 'https://ci.example.test/queue/item/1/api/json?tree=id,cancelled,task[fullName],executable[number,url]')

    def test_environments_fields_and_accounts_shrink_to_the_generic_core(self):
        from teams_assistant import connections, jira_actions, policies, provider
        with org_profile.installed(EMPTY):
            self.assertEqual([item.name for item in policies.requested_environments('test on stage1 then rc')], ['rc'])
            self.assertEqual(set(jira_actions.field_specs()), set(jira_actions.CORE_FIELD_SPECS))
            with self.assertRaises(jira_actions.AtlassianActionError):
                jira_actions._sprint_field()
            self.assertEqual(provider.account_selection_schema()['maxItems'], 0)
            self.assertFalse(org_profile.valid_account_selection(['aws']))
            with self.assertRaises(connections.ConnectionDoctorError):
                connections.required_codex_connections({}, needed_accounts=['aws'])
            self.assertEqual(connections.ConnectionSettings.from_config({}).oauth_servers, {})
        self.assertEqual([item.name for item in policies.requested_environments('test on stage1 then release-candidate')],
                         ['stage1', 'rc'])

    def test_consent_and_watch_have_no_default_organization(self):
        from teams_assistant import native_watch
        from teams_assistant.native_delivery import DeliveryError, read_delivery_credentials
        with org_profile.installed(EMPTY):
            self.assertEqual(native_watch.remote_targets([], ['web-api']), ({}, False))
            with self.assertRaises(DeliveryError):
                read_delivery_credentials()
            self.assertEqual(org_profile.active().browser_scope(),
                             {'console_hosts': [], 'staging_host_template': '', 'auth_host': '', 'jenkins_origin': ''})


class NoHardCodedOrganizationTests(unittest.TestCase):
    def test_code_never_names_an_organization_value(self):
        """Every organization value reaches code through the profile, so no example value appears in shipped code."""
        values = set()

        def collect(value):
            if isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str) and len(value) >= 6 and not value.startswith('customfield_'):
                values.add(value.removeprefix('~/'))
        collect(example_organization.CONFIG)
        values |= {'example.test', 'example-org'}
        values -= {'cloudwatch'}   # The generic default AWS MCP server name, not an organization value.
        sources = [path for pattern in ('*.py', '*.mjs', '*.ps1') for path in (ROOT / 'scripts').rglob(pattern)
                   if '__pycache__' not in path.parts]
        for path in sources:
            text = path.read_text(encoding='utf-8')
            for value in sorted(values):
                with self.subTest(path=path.name, value=value):
                    self.assertNotIn(value, text)


if __name__ == '__main__':
    unittest.main()
