"""A failed member read at send retries the finished reply and never sends it; rejected after a small cap."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.delivery import MEMBERSHIP_FAILURE_LIMIT, MEMBERSHIP_RETRY_SECONDS
from teams_assistant.membership import MembershipPolicy
import test_teams_assistant_engine as engine_tests   # Module, not the class: its tests must not run twice.
from test_teams_assistant_engine import TENANT, WORK_TENANT, message

QUESTION='What changed in PROJ-12?'


class SendMembershipRetryTests(unittest.TestCase):
    setUp=engine_tests.AssistantTests.setUp
    trusted_work_worker=engine_tests.AssistantTests.trusted_work_worker

    def row(self):return dict(self.store.db.execute('SELECT * FROM messages').fetchone())

    def answer_then(self,change):
        original=self.ai.answer
        def answer(*args,**kwargs):
            result=original(*args,**kwargs);change()
            return result
        self.ai.answer=answer

    def retry(self,worker,seconds=MEMBERSHIP_RETRY_SECONDS+1):
        self.now+=seconds;worker.cycle()

    def test_one_failed_member_read_keeps_the_reply_and_sends_it_once_the_check_passes(self):
        worker=self.trusted_work_worker();self.graph.incoming=[message()]
        self.answer_then(lambda:self.work_members[1].update(email=None))
        worker.cycle()
        row=self.row()
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(row['state'],'prepared');self.assertTrue(row['reply'])
        self.assertEqual(row['next_attempt'],self.now+MEMBERSHIP_RETRY_SECONDS)
        self.assertEqual(row['last_error'],'Recipient membership check failed (member_email); '
                                           f'retry scheduled, failure 1 of {MEMBERSHIP_FAILURE_LIMIT}')
        self.work_members[1]['email']='colleague'+'@company.example'
        self.retry(worker,seconds=10)   # Before the backoff: nothing is tried.
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.row()['state'],'prepared')
        self.retry(worker)
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(len(self.graph.sent),1)

    def test_membership_failing_every_check_never_sends_and_rejects_after_the_cap(self):
        worker=self.trusted_work_worker();self.graph.incoming=[message()]
        self.answer_then(lambda:self.work_members[1].update(email='colleague'+'@other.example'))
        worker.cycle()
        states=[self.row()['state']]
        for _ in range(MEMBERSHIP_FAILURE_LIMIT+1):
            self.retry(worker);states.append(self.row()['state'])
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(states,['prepared']*(MEMBERSHIP_FAILURE_LIMIT-1)+['rejected']*3)
        self.assertEqual(self.row()['last_error'],'Recipient membership no longer permitted (member_email)')
        self.assertEqual(self.row()['next_attempt'],0)

    def test_each_failed_check_names_its_fixed_reason_and_no_identity(self):
        cases=(('self_missing',lambda:self.work_members.pop(0)),
               ('sender_missing',lambda:self.work_members.pop(1)),
               ('member_guest',lambda:self.work_members[1].update(roles=['guest'])),
               ('member_tenant',lambda:self.work_members[1].update(tenantId='33333333-3333-4333-8333-333333333333')),
               ('member_malformed',lambda:self.work_members[1].update(userId='')))
        for reason,change in cases:
            with self.subTest(reason=reason):
                self.doCleanups();self.setUp()
                worker=self.trusted_work_worker();self.graph.incoming=[message()];self.answer_then(change)
                worker.cycle()
                error=self.row()['last_error']
                self.assertEqual(self.graph.sent,[])
                self.assertIn(f'({reason})',error)
                for value in ('colleague','company.example',TENANT,WORK_TENANT,QUESTION):
                    self.assertNotIn(value,error)

    def test_a_progress_note_failure_leaves_the_unfinished_reply_to_the_final_check(self):
        worker=self.trusted_work_worker();self.graph.incoming=[message()];worker.poll_chats()
        row=self.row();self.store.update(row['key'],'generating',attempts=1)
        self.work_members[1]['email']=None
        self.assertFalse(worker.delivery.can_send(row,{'kind':'chat','chat_id':'chat'}))
        saved=self.row()
        self.assertEqual((saved['state'],saved['last_error']),('generating',None))

    def test_policy_refusal_matches_allows(self):
        policy=MembershipPolicy({'tenant_id':TENANT,'trusted_work_tenants':[{'tenant_id':WORK_TENANT,'email_domains':['company.example']}]})
        members=({'userId':'a','tenantId':TENANT},{'userId':'b','tenantId':WORK_TENANT,'email':'b'+'@company.example'},
                 None,{'userId':' ','tenantId':TENANT},{'userId':'a','tenantId':TENANT,'roles':[3]},
                 {'userId':'a','tenantId':TENANT,'roles':['Guest']},{'userId':'a','tenantId':'not-a-uuid'},
                 {'userId':'b','tenantId':'33333333-3333-4333-8333-333333333333'},
                 {'userId':'b','tenantId':WORK_TENANT},{'userId':'b','tenantId':WORK_TENANT,'email':'b'+'@other.example'})
        expected=(None,None,'member_malformed','member_malformed','member_malformed','member_guest','member_malformed',
                  'member_tenant','member_email','member_email')
        self.assertEqual(tuple(policy.refusal(member) for member in members),expected)
        self.assertEqual(tuple(policy.allows(member) for member in members),tuple(value is None for value in expected))


if __name__=='__main__':
    unittest.main()
