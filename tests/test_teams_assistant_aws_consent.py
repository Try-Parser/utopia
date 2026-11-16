"""Parent AWS device bindings; synthetic profiles only, no real login or browser."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.connections import ConnectionDoctorError
from teams_assistant.work_auth import AwsSessionConsent


class AwsConsentTests(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        self.config=Path(directory.name)/'config'
        self.config.write_text('[profile fixture]\nsso_session = fixture\nsso_account_id = 123456789012\n'
            'sso_role_name = FixtureReadOnly\n[sso-session fixture]\nsso_region = us-east-2\n'
            'sso_start_url = https://fixture.awsapps.com/start\n',encoding='utf-8')
        self.client=Mock()
        self.client.__enter__=Mock(return_value=self.client)
        self.client.__exit__=Mock()
        self.client.aws_device_approval.return_value={'status':'approved','cleanup_confirmed':True}
        self.client.evidence.return_value={'driver_cleanup_confirmed':True,'owned_targets_remaining':0,'unknown_target_effect':False}
        self.factory=Mock(return_value=self.client)
        self.admission=Mock()
        self.consent=AwsSessionConsent('fixture','owner@example.invalid',admission=self.admission,  # ai-department-allow: email
                                      transport=self.factory,config_file=self.config)

    def test_only_profile_bound_issued_device_urls_reach_the_private_browser(self):
        contract=json.loads((ROOT/'apps/teams-assistant/work-auth.contract.json').read_text(encoding='utf-8'))
        for vector in contract['aws_device_vectors']:
            with self.subTest(vector=vector['id']):
                if vector['allowed']:
                    bindings=self.consent._bindings(vector['url'],'ABCD-EFGH')
                    self.assertEqual(bindings['account_id'],'123456789012')
                    self.assertEqual(bindings['region'],'us-east-2')
                else:
                    with self.assertRaises(ConnectionDoctorError):self.consent._bindings(vector['url'],'ABCD-EFGH')
        self.factory.assert_not_called()

    def test_approval_uses_parent_identity_and_checks_connector_cleanup(self):
        self.assertEqual(self.consent.authorize('https://device.sso.us-east-2.amazonaws.com/','ABCD-EFGH'),'approved')
        self.assertEqual(self.admission.call_count,2)
        bindings=self.client.aws_device_approval.call_args.args[0]
        self.assertEqual(bindings['owner_email'],'owner@example.invalid')  # ai-department-allow: email
        self.assertEqual(bindings['start_url'],'https://fixture.awsapps.com/start')
        self.client.__exit__.assert_called_once()

    def test_unknown_template_and_observed_login_do_not_claim_approval(self):
        for status,expected in (('unsupported','no_verdict'),('blocked','credentials_requested')):
            with self.subTest(status=status):
                self.client.aws_device_approval.return_value={'status':status,'cleanup_confirmed':True}
                self.assertEqual(self.consent.authorize('https://device.sso.us-east-2.amazonaws.com/','ABCD-EFGH'),expected)

    def test_revoked_admission_prevents_connection_and_effects(self):
        self.admission.side_effect=ConnectionDoctorError('native_admission','Fixture revocation')
        with self.assertRaises(ConnectionDoctorError):
            self.consent.authorize('https://device.sso.us-east-2.amazonaws.com/','ABCD-EFGH')
        self.factory.assert_not_called()
        self.client.aws_device_approval.assert_not_called()

    def test_failed_cleanup_cannot_be_accepted_as_success(self):
        self.client.evidence.return_value={'driver_cleanup_confirmed':False,'owned_targets_remaining':1}
        with self.assertRaises(ConnectionDoctorError):
            self.consent.authorize('https://device.sso.us-east-2.amazonaws.com/','ABCD-EFGH')

    def test_unsafe_profile_or_link_is_refused_before_browser(self):
        for content in ('[profile fixture]\nsso_account_id = invalid\n',
                        self.config.read_text(encoding='utf-8').replace('fixture.awsapps.com','untrusted.invalid')):
            self.config.write_text(content,encoding='utf-8')
            with self.assertRaises(ConnectionDoctorError):
                self.consent.authorize('https://device.sso.us-east-2.amazonaws.com/','ABCD-EFGH')
        self.factory.assert_not_called()


if __name__=='__main__':unittest.main()
