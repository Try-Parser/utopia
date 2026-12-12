"""A failed member read at send retries the finished reply and never sends it; rejected after a small cap."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import grounding
from teams_assistant.answer_result import FALLBACK_NOTE, AnswerResult, reconcile_failure, reconcile_or_tool_free
from teams_assistant.delivery import FACTS_LOST, MEMBERSHIP_FAILURE_LIMIT, MEMBERSHIP_RETRY_SECONDS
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


class GroundingAcrossRetryTests(unittest.TestCase):
    """A reply retried after a failed member check keeps its memory-only grounding facts, or is regenerated."""
    setUp=engine_tests.AssistantTests.setUp
    trusted_work_worker=engine_tests.AssistantTests.trusted_work_worker
    row=SendMembershipRetryTests.row
    FALLBACK={'decision':'answer','reply':'PROJ-12 was deployed yesterday.','source_ids':[]}
    DIAGNOSTIC={'version':1,'stage':'readonly_validation','code':'missing_evidence','error_class':'ReadOnlyError'}

    def wire(self,investigate):
        self.reviewed=[]
        def review(question,reply,history,context=(),evidence=None):
            self.reviewed.append((reply,evidence));return {'safe':True,'grounded':True,'unsupported':[]}
        self.ai.review_reply_privacy=review
        calls=[]
        def answered(*args,**kwargs):   # The member read fails once, after the first answer was written.
            result=investigate(*args,**kwargs);calls.append(1)
            if len(calls)==1:self.work_members[1]['email']=None
            return result
        self.ai.investigate=answered

    def tool_free(self):
        fallback=Mock(return_value=AnswerResult((self.FALLBACK,[]),provider='fixture'))
        failing=Mock(side_effect=reconcile_failure(self.DIAGNOSTIC))
        return lambda q,knowledge,history=(),**inputs:reconcile_or_tool_free(Mock(answer_without_tools=fallback),failing,q,history)

    def fail_then_pass(self,worker):
        worker.cycle()
        self.assertEqual((self.row()['state'],self.graph.sent,self.reviewed),('prepared',[],[]))
        self.work_members[1]['email']='colleague'+'@company.example'
        self.now+=MEMBERSHIP_RETRY_SECONDS+1

    def test_a_tool_free_reply_is_judged_as_tool_free_after_the_retry_and_keeps_its_owner_note(self):
        worker=self.trusted_work_worker();self.graph.incoming=[message()];self.wire(self.tool_free())
        self.fail_then_pass(worker);worker.cycle()
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.reviewed,[(self.FALLBACK['reply'],[dict(grounding.TOOL_FREE)])])
        self.assertTrue(self.row()['last_error'].startswith(FALLBACK_NOTE))
        self.assertEqual(worker.delivery.held_facts,{})

    def test_lost_facts_are_regenerated_and_never_sent_unjudged(self):
        for lose in ('restart','eviction'):
            with self.subTest(lose=lose):
                self.doCleanups();self.setUp()
                worker=self.trusted_work_worker();self.graph.incoming=[message()];self.wire(self.tool_free())
                with patch('teams_assistant.delivery.MAX_HELD_FACTS',0 if lose=='eviction' else 64):
                    self.fail_then_pass(worker)
                if lose=='restart':worker.delivery.held_facts.clear()
                worker.cycle()
                row=self.row()
                self.assertEqual((row['state'],row['reply'],row['last_error']),('queued',None,FACTS_LOST))
                self.assertEqual((self.graph.sent,self.reviewed),([],[]))
                worker.cycle()   # Regenerated with fresh facts, then judged before it is sent.
                self.assertEqual(self.row()['state'],'sent')
                self.assertEqual(self.reviewed,[(self.FALLBACK['reply'],[dict(grounding.TOOL_FREE)])])

    def test_research_and_native_replies_keep_their_evidence_across_the_retry(self):
        source={'id':'PROJ-12','title':'PROJ-12','text':'PROJ-12 is In Review.'}
        answer={'decision':'answer','reply':'PROJ-12 is In Review.','source_ids':['PROJ-12']}
        observed=({'tool':'jira','text':'PROJ-12 In Review'},)
        cases=(('research',AnswerResult((answer,[source])),['PROJ-12']),
               ('native',AnswerResult((answer,[]),native=True,observed=observed),['native-tool-audit',grounding.OBSERVED_ID]))
        for kind,result,expected in cases:
            with self.subTest(kind=kind):
                self.doCleanups();self.setUp()
                worker=self.trusted_work_worker();self.graph.incoming=[message()]
                self.wire(lambda q,knowledge,history=(),**inputs:result)
                with patch.object(grounding,'native_metadata',return_value={'audit':{'invoked_tools':['jira']}}):
                    self.fail_then_pass(worker);worker.cycle()
                self.assertEqual(self.row()['state'],'sent');self.assertEqual(len(self.reviewed),1)
                self.assertEqual([item['id'] for item in self.reviewed[0][1] or ()],expected)


if __name__=='__main__':
    unittest.main()
