"""Cross-tenant trust requires explicit tenant and exact company-domain evidence."""
from pathlib import Path
import hashlib
import json
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.membership import MembershipPolicy

HOME='11111111-1111-4111-8111-111111111111'
WORK='22222222-2222-4222-8222-222222222222'
OTHER='33333333-3333-4333-8333-333333333333'


def rule(tenant=WORK,domains=None):
    return {'tenant_id':tenant,'email_domains':['company.example'] if domains is None else domains}


def member(tenant=WORK,domain='company.example',**extra):
    return {'userId':'colleague','tenantId':tenant,'email':'colleague'+'@'+domain,'roles':['owner'],**extra}


class MembershipTests(unittest.TestCase):
    def policy(self,rules=None):
        return MembershipPolicy({'tenant_id':HOME,'trusted_work_tenants':[rule()] if rules is None else rules})

    def test_versioned_authorization_vectors(self):
        path=Path(__file__).resolve().parents[1]/'apps/teams-assistant/membership.contract.json'
        raw=path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'8fbae077057d4d06562a1eb5d37635ea206ffd49c50791e4c348cec7912e0ee8')
        contract=json.loads(raw)
        self.assertEqual(contract['version'],1)
        policy=MembershipPolicy(contract['config'])
        for case in contract['cases']:
            with self.subTest(case=case['name']):
                self.assertEqual(policy.allows(case['member']),case['allowed'])

    def test_home_accounts_keep_existing_access_without_external_rules(self):
        policy=self.policy([])
        self.assertTrue(policy.allows({'userId':'me','tenantId':HOME}))
        self.assertFalse(policy.allows(member()))

    def test_trusted_work_requires_tenant_and_exact_domain_together(self):
        policy=self.policy()
        self.assertTrue(policy.allows(member()))
        self.assertTrue(policy.allows(member(domain='COMPANY.EXAMPLE')))
        self.assertFalse(policy.allows(member(tenant=OTHER)))
        for domain in ('company.example.attacker.example','sub.company.example','company-example','company.example.',''):
            self.assertFalse(policy.allows(member(domain=domain)))

    def test_display_name_and_message_claims_cannot_authorize_sender(self):
        policy=self.policy()
        self.assertFalse(policy.allows(member(tenant=OTHER,displayName='Company engineer')))
        self.assertFalse(policy.allows(member(email=None,displayName='colleague'+'@company.example')))

    def test_guest_unknown_identity_and_invalid_addresses_are_rejected(self):
        policy=self.policy()
        for patch in ({'roles':['guest']},{'roles':['Guest']},{'roles':[None]},{'roles':None},{'userId':None},{'tenantId':None},
                      {'email':'bad@@company.example'},{'email':'name @company.example'},{'email':'name\n@company.example'},{'email':[]}):  # ai-department-allow: email (synthetic malformed addresses)
            self.assertFalse(policy.allows(member(**patch)))
        self.assertFalse(policy.allows(member(tenant=HOME,roles=['guest'])))

    def test_invalid_config_fails_closed_instead_of_broadening_trust(self):
        invalid=[None,{},[{}],[rule(tenant=None)],[rule(tenant='not-a-uuid')],[rule(tenant=HOME)],
                 [rule(),rule()],[rule(domains=[])],[rule(domains=['*.company.example'])],
                 [rule(domains=['https://company.example'])],[rule(domains=['company.example:443'])],
                 [rule(domains=[None])],[rule(domains=['company.example '])],[rule(domains=['x'*64+'.example'])]]
        for rules in invalid:
            with self.subTest(rules=rules),self.assertRaises(ValueError):
                MembershipPolicy({'tenant_id':HOME,'trusted_work_tenants':rules})


if __name__=='__main__':unittest.main()
