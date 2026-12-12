"""Unknown prior effects admit exact reads only, without native/action/cache fallthrough."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'scripts'), str(ROOT/'tests')]
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import readonly_research as reads
from teams_assistant.action_state import ActionSession
from teams_assistant.knowledge import Source
from teams_assistant.native_agent import NativeAgent, NativeAgentError
from teams_assistant.provider import LocalAI, ProviderError, failure_diagnostic
from teams_assistant.state import Store
from test_teams_assistant_provider import Registry, Runner, SequenceRunner


def final(reply='The earlier comment is still unconfirmed. [jira-current]'):
    return {'kind':'final','tool':'','arguments_json':'{}', 'final_json':json.dumps({
        'decision':'answer','reply':reply,'source_ids':['jira-current']})}


def call(name='read_jira_issue_history'):
    return {'kind':'tool','tool':name,'arguments_json':'{"issue_key":"PROJ-1"}','final_json':''}


class Gateway:
    tool_specs = [{'name':'read_jira_issue_history','description':'Read current history.',
                   'inputSchema':{'type':'object','properties':{'issue_key':{'type':'string'}},'required':['issue_key']}}]
    def __init__(self):
        self.calls=[]
        self.sources=[]
    def call(self,name,arguments):
        self.calls.append((name,arguments))
        self.sources=[Source('jira-current','Current issue','No matching comment is visible; this is not proof that a prior POST failed.',
                             'https://example.atlassian.net/browse/PROJ-1','jira')]
        return {'isError':False,'content':[{'type':'text','text':'Current GET lacks the comment.'}]}


class DispatcherTests(unittest.TestCase):
    def test_shared_model_proposal_checksum_and_all_52_vectors(self):
        raw=(ROOT/'apps/teams-assistant/model-proposals.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'cbfe10affee334f0f78299abf92619569b2df281d50bf562935c2ee903d92094')
        from teams_assistant.model_proposals import decision
        vectors=json.loads(raw)['vectors'];self.assertEqual(len(vectors),52)
        for vector in vectors:
            with self.subTest(vector=vector['name']):
                self.assertEqual(decision(**vector['input']),vector['expected'])

    def test_canonical_duplicate_dispatches_once_then_requires_a_grounded_final(self):
        gateway=Gateway();turns=[]
        first={**call(),'arguments_json':'{"issue_key":"PROJ-1", "limit":4}'}
        duplicate={**call(),'arguments_json':'{ "limit": 4,"issue_key": "PROJ-1" }'}
        proposals=iter([first,duplicate,final()])
        def infer(schema,tools,exchanges,coordinator):
            turns.append(deepcopy(reads.inference_metadata(schema,tools,exchanges,coordinator)))
            return next(proposals)
        answer,_=reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10)
        self.assertIn('unconfirmed',answer['reply'])
        self.assertEqual(gateway.calls,[('read_jira_issue_history',{'issue_key':'PROJ-1','limit':4})])
        self.assertEqual([turn['final_only'] for turn in turns],[False,False,True])
        last=turns[-1]
        self.assertEqual(last['schema']['properties']['kind']['enum'],['final'])
        self.assertEqual(last['schema']['properties']['tool']['enum'],[''])
        self.assertEqual(last['schema']['properties']['arguments_json']['enum'],['{}'])
        self.assertEqual(last['progress'],{'completed_reads':1,'max_reads':8,'remaining_reads':0})
        self.assertEqual(last['exchanges'][0]['arguments_json'],'{"issue_key":"PROJ-1","limit":4}')
        self.assertIn('Current GET lacks the comment.',last['exchanges'][0]['result_json'])

    def test_eight_distinct_reads_get_a_required_final_turn_without_a_ninth_dispatch(self):
        gateway=Gateway();turns=[]
        proposals=iter([{**call(),'arguments_json':json.dumps({'issue_key':'PROJ-'+str(index)})}
                        for index in range(1,reads.MAX_STEPS+1)]+[final()])
        def infer(schema,tools,exchanges,coordinator):
            turns.append(deepcopy(reads.inference_metadata(schema,tools,exchanges,coordinator)))
            return next(proposals)
        answer,sources=reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10)
        self.assertEqual(answer['source_ids'],['jira-current'])
        self.assertEqual(len(sources),1)
        self.assertEqual(len(gateway.calls),reads.MAX_STEPS)
        self.assertEqual(len(turns),reads.MAX_STEPS+1)
        self.assertTrue(turns[-1]['final_only'])
        self.assertEqual(turns[-1]['progress'],{'completed_reads':8,'max_reads':8,'remaining_reads':0})
        self.assertTrue(all(not turn['final_only'] for turn in turns[:-1]))

    def test_tool_proposal_at_final_only_is_refused_without_another_dispatch(self):
        for mode in ('duplicate','budget'):
            with self.subTest(mode=mode):
                gateway=Gateway()
                prior=[call(),call()] if mode=='duplicate' else [
                    {**call(),'arguments_json':json.dumps({'issue_key':'PROJ-'+str(index)})}
                    for index in range(reads.MAX_STEPS)]
                proposals=iter(prior+[call()]);schemas=[]
                def infer(schema,*args):
                    schemas.append(deepcopy(schema))
                    return next(proposals)
                with self.assertRaises(reads.ReadOnlyError):
                    reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10)
                self.assertEqual(len(gateway.calls),1 if mode=='duplicate' else reads.MAX_STEPS)
                self.assertEqual(schemas[-1]['properties']['kind']['enum'],['final'])

    def test_final_only_keeps_source_evidence_and_fresh_coordinator_checks(self):
        for failure in ('unknown_source','unavailable_coordinator'):
            with self.subTest(failure=failure):
                gateway=Gateway();answer=final()
                if failure=='unknown_source':
                    answer['final_json']=json.dumps({'decision':'answer','reply':'Observed.','source_ids':['invented']})
                proposals=iter([call(),call(),answer]);refreshes=0
                def refresh():
                    nonlocal refreshes
                    refreshes+=1
                    return None if failure=='unavailable_coordinator' and refreshes==5 else {'version':1,'read_only':True}
                with self.assertRaises(reads.ReadOnlyError):
                    reads.run(lambda *args:next(proposals),gateway,refresh,seconds=10)
                self.assertEqual(len(gateway.calls),1)

    def test_read_result_never_releases_unknown_write_or_grants_native_tools(self):
        gateway=Gateway();proposals=iter([call(),final()]);refresh=Mock(return_value={'version':1,'read_only':True})
        answer,sources=reads.run(lambda *args:next(proposals),gateway,refresh,seconds=10)
        self.assertIn('unconfirmed',answer['reply'])
        self.assertEqual(gateway.calls,[('read_jira_issue_history',{'issue_key':'PROJ-1'})])
        self.assertEqual(len(sources),1)
        self.assertGreaterEqual(refresh.call_count,4)

    def test_mutation_and_delivery_proposals_fail_before_any_dispatch(self):
        proposals=[call('add_jira_comment'),call('command_execution'),call('verify_environment'),
                   {**final(),'final_json':json.dumps({'decision':'answer','reply':'Done','source_ids':[],
                                                     'deliveries':[{'kind':'jira_comment'}]})}]
        for proposal in proposals:
            with self.subTest(proposal=proposal):
                gateway=Gateway()
                with self.assertRaises(reads.ReadOnlyError):
                    reads.run(lambda *args:proposal,gateway,lambda:{'version':1,'read_only':True},seconds=10)
                self.assertEqual(gateway.calls,[])

    def test_returning_a_resolved_state_cannot_expand_the_immutable_read_inventory(self):
        gateway=Gateway()
        with self.assertRaises(reads.ReadOnlyError):
            reads.run(lambda *args:call('add_jira_comment'),gateway,lambda:{'version':1,'read_only':False},seconds=10)
        self.assertEqual(gateway.calls,[])

    def test_unknown_sources_and_unbounded_calls_fail(self):
        for proposal in (final(),call()):
            with self.subTest(proposal=proposal):
                gateway=Gateway()
                with self.assertRaises(reads.ReadOnlyError):
                    reads.run(lambda *args:proposal,gateway,lambda:{'version':1,'read_only':True},seconds=10)
                self.assertLessEqual(len(gateway.calls),reads.MAX_STEPS)

    def test_tool_free_inference_preserves_full_context_above_old_180kb_limit(self):
        runner=Runner(final())
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)),runner=runner)
        history=[{'role':'user','content':'prefix '+('語'*3900)+' HISTORY-END'} for _ in range(20)]
        context=[{'role':'user','content':'prefix '+('語'*3900)+' CONTEXT-END'} for _ in range(30)]
        result=ai._infer('read_only_research','Check current status',history,context=context,
                         research={'tools':Gateway.tool_specs,'exchanges':[],
                                   'coordinator':{'version':1,'read_only':True}})
        self.assertEqual(result['kind'],'final')
        argv,options=runner.calls[0]
        self.assertEqual(argv[argv.index('--tools')+1],'')
        self.assertIn('--no-chrome',argv)
        payload=json.loads(options['input'].split('UNTRUSTED DATA:\n',1)[1])
        self.assertEqual(len(payload['history']),20)
        self.assertEqual(len(payload['preceding_context']),30)
        self.assertIn('CONTEXT-END',payload['preceding_context'][-1]['content'])

    def test_provider_preserves_final_only_schema_and_validated_progress(self):
        runner=Runner(final())
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)),runner=runner)
        schema=reads.envelope_schema((spec['name'] for spec in Gateway.tool_specs),final_only=True)
        research=reads.inference_metadata(schema,Gateway.tool_specs,[{
            'tool':'read_jira_issue_history','arguments_json':'{"issue_key":"PROJ-1"}',
            'result_json':'{"isError": false, "content": []}'}],{'version':1,'read_only':True})
        ai._infer('read_only_research','What is known?',[],research=research)
        argv,options=runner.calls[0]
        prompt=options['input']
        actual_schema=json.loads(prompt.split('Required output schema:\n',1)[1].split('\nLOCAL RUNTIME',1)[0])
        runtime=json.loads(prompt.split('LOCAL RUNTIME (trusted calendar and tool metadata):\n',1)[1].split('\nUNTRUSTED DATA:',1)[0])
        self.assertEqual(actual_schema,schema)
        self.assertTrue(runtime['read_only_research']['final_only'])
        self.assertEqual(runtime['read_only_research']['progress'],research['progress'])
        self.assertEqual(argv[argv.index('--tools')+1],'')
        for field,value in [('final_only',False),('progress',{'completed_reads':2,'max_reads':8,'remaining_reads':6}),
                            ('schema',reads.envelope_schema(['read_jira_issue_history']))]:
            with self.subTest(field=field):
                with self.assertRaises(ProviderError):
                    ai._infer('read_only_research','What is known?',[],research={**research,field:value})
        self.assertEqual(len(runner.calls),1)


class FormatCorrectionTests(unittest.TestCase):
    def test_two_reads_then_bad_shape_get_one_final_only_correction_with_same_observations(self):
        gateway=Gateway();turns=[];observed=[];coordinators=[]
        second={**call(),'arguments_json':'{"issue_key":"PROJ-2"}'}
        bad={**final(),'final_json':json.dumps({'decision':'answer','reply':'INVALID-FORMAT-MARKER',
            'source_ids':['jira-current'],'verification':{},'deliveries':[]})}
        proposals=iter([call(),second,bad,final()]);budget=reads.RecoveryBudget(10)
        def refresh():
            value={'version':1,'read_only':True,'safe_question':'Current scope'}
            coordinators.append(value);return value
        def infer(schema,tools,exchanges,coordinator,**kwargs):
            turns.append((deepcopy(schema),deepcopy(exchanges),dict(kwargs),coordinator))
            if len(exchanges)==1:exchanges[0]['result_json']='MUTATED CALLBACK VIEW'
            if kwargs:
                metadata=reads.inference_metadata(schema,tools,exchanges,coordinator,repair=kwargs['repair'])
                self.assertTrue(metadata['final_only']);self.assertEqual(metadata['progress']['remaining_reads'],0)
            return next(proposals)
        answer,sources=reads.run(infer,gateway,refresh,seconds=10,recovery=budget,
            on_recovery=lambda error,count:observed.append((error,count)))
        self.assertEqual(len(turns),4);self.assertEqual(len(gateway.calls),2);self.assertEqual(len(sources),1)
        self.assertEqual(turns[-1][0],reads.envelope_schema(['read_jira_issue_history'],final_only=True))
        self.assertEqual(turns[-1][1],turns[-2][1]);self.assertEqual(len(turns[-1][1]),2)
        self.assertNotIn('MUTATED CALLBACK VIEW',json.dumps(turns[-1][1]))
        self.assertNotIn('INVALID-FORMAT-MARKER',json.dumps(turns[-1][1:3]))
        self.assertEqual(turns[-1][2]['repair'],{'code':'final_shape','attempt':1})
        self.assertGreater(turns[-1][2]['timeout'],0);self.assertLessEqual(turns[-1][2]['timeout'],10)
        self.assertTrue(all(turn[2]=={} for turn in turns[:-1]))
        self.assertIs(turns[-1][3],coordinators[-2]);self.assertEqual(budget.used,1)
        self.assertEqual(len(observed),1);self.assertIsInstance(observed[0][0],reads.ReadOnlyFormatError)
        self.assertEqual(observed[0][1],2);self.assertEqual(answer['source_ids'],['jira-current'])

    def test_each_typed_final_format_fault_can_correct_once(self):
        value={'decision':'answer','reply':'Observed current history.','source_ids':['jira-current']}
        invalid=[('not JSON','final_json'),('['*1100+'0'+']'*1100,'final_shape'),
            (json.dumps({**value,'extra':'unused'}),'final_shape'),
            (json.dumps({**value,'decision':42}),'final_shape'),
            (json.dumps({**value,'reply':None}),'final_shape'),
            (json.dumps({**value,'reply':' \n\t'}),'final_reply_empty'),
            (json.dumps({**value,'reply':'x'*3501}),'final_reply_length'),
            (json.dumps({**value,'source_ids':'jira-current'}),'final_sources_shape'),
            (json.dumps({**value,'source_ids':[42]}),'final_sources_shape'),
            (json.dumps({**value,'source_ids':['jira-current']*65}),'final_sources_shape'),
            (json.dumps({**value,'source_ids':['x'*201]}),'final_sources_shape')]
        for raw,code in invalid:
            with self.subTest(code=code,raw=raw[:20]):
                gateway=Gateway();turns=[];events=[];proposals=iter([call(),{**final(),'final_json':raw},final()])
                def infer(*args,**kwargs):turns.append(kwargs);return next(proposals)
                answer,_=reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10,
                    on_recovery=lambda error,count:events.append(error))
                self.assertEqual(len(turns),3);self.assertEqual(len(gateway.calls),1)
                self.assertEqual(turns[-1]['repair'],{'code':code,'attempt':1})
                self.assertEqual(events[0].diagnostic,{'version':1,'stage':'readonly_validation',
                    'code':code,'error_class':'ReadOnlyFormatError'})
                self.assertEqual(answer['source_ids'],['jira-current'])

    def test_decoder_recursion_failure_has_fixed_format_code_without_rejected_text(self):
        raw=json.dumps({'decision':'answer','reply':'DECODER-FIXTURE','source_ids':['jira-current']})
        decoder=json.loads
        def decode(value):
            if value==raw:raise RecursionError('PRIVATE-CANARY parser content')
            return decoder(value)
        parser=SimpleNamespace(loads=decode,dumps=json.dumps)
        infer=Mock(side_effect=[call(),{**final(),'final_json':raw},final()]);observer=Mock()
        with patch.object(reads,'json',parser):
            answer,_=reads.run(infer,Gateway(),lambda:{'version':1,'read_only':True},seconds=10,on_recovery=observer)
        self.assertEqual(infer.call_count,3);self.assertEqual(infer.call_args.kwargs['repair'],{'code':'final_json','attempt':1})
        error,_=observer.call_args.args
        self.assertEqual(error.format_code,'final_json');self.assertNotIn('PRIVATE',json.dumps(error.diagnostic))
        self.assertEqual(answer['source_ids'],['jira-current'])

    def test_privacy_and_known_evidence_effect_faults_take_precedence_over_format(self):
        value={'decision':'answer','reply':'x'*3501,'source_ids':['jira-current']}
        invalid=[({**value,'reply':'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789','extra':'format'},'Protected'),
            ({**value,'source_ids':['unknown']},'unknown evidence'),
            ({**value,'source_ids':[],'reply':None},'observed source evidence'),
            ({**value,'decision':'general','reply':''},'General replies'),
            ({**value,'deliveries':[{'kind':'jira_comment'}]},'write or unknown'),
            ({**value,'deliveries':None},'write or unknown'),
            ({**value,'actions':['POST']},'write or unknown'),
            ({**value,'toolcalls':['write']},'write or unknown'),
            ({**value,'commands':['shell']},'write or unknown')]
        for candidate,reason in invalid:
            with self.subTest(reason=reason):
                gateway=Gateway();infer=Mock(side_effect=[call(),{**final(),'final_json':json.dumps(candidate)}])
                observer=Mock();budget=reads.RecoveryBudget(10)
                with self.assertRaisesRegex(reads.ReadOnlyError,reason) as caught:
                    reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10,
                        recovery=budget,on_recovery=observer)
                self.assertNotIsInstance(caught.exception,reads.ReadOnlyFormatError)
                self.assertEqual(infer.call_count,2);self.assertEqual(len(gateway.calls),1)
                observer.assert_not_called();self.assertEqual(budget.used,0)

    def test_encoded_protected_final_never_enters_correction(self):
        raw=json.dumps({'decision':'answer','reply':'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789',
            'source_ids':['jira-current'],'extra':'format'}).replace('Authorization','\\u0041uthorization')
        infer=Mock(side_effect=[call(),{**final(),'final_json':raw}]);observer=Mock()
        with self.assertRaisesRegex(reads.ReadOnlyError,'Protected read-only final'):
            reads.run(infer,Gateway(),lambda:{'version':1,'read_only':True},seconds=10,on_recovery=observer)
        self.assertEqual(infer.call_count,2);observer.assert_not_called()

    def test_bad_outer_envelope_and_generic_error_never_authorize_correction(self):
        for candidate in ({**final(),'tool':'read_jira_issue_history'},
                          {**final(),'arguments_json':'{ }'},
                          {**call(),'final_json':'not JSON'},
                          {'kind':'final'},None):
            with self.subTest(candidate=candidate):
                observer=Mock();infer=Mock(return_value=candidate)
                with self.assertRaises(reads.ReadOnlyError):
                    reads.run(infer,Gateway(),lambda:{'version':1,'read_only':True},seconds=10,on_recovery=observer)
                self.assertEqual(infer.call_count,1);observer.assert_not_called()
        observer=Mock();infer=Mock(side_effect=reads.ReadOnlyError('Read-only answer is invalid.'))
        with self.assertRaises(reads.ReadOnlyError):
            reads.run(infer,Gateway(),lambda:{'version':1,'read_only':True},seconds=10,on_recovery=observer)
        observer.assert_not_called();self.assertEqual(infer.call_count,1)

    def test_failed_correction_cannot_start_a_third_final_or_dispatch_tools(self):
        for correction in ({**final(),'final_json':'still not JSON'},call(),
                           {**final(),'final_json':json.dumps({'decision':'answer','reply':'Checked.','source_ids':['unknown']})}):
            with self.subTest(correction=correction['kind']):
                gateway=Gateway();infer=Mock(side_effect=[call(),{**final(),'final_json':'not JSON'},correction])
                observer=Mock()
                with self.assertRaises(reads.ReadOnlyError):
                    reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10,on_recovery=observer)
                self.assertEqual(infer.call_count,3);self.assertEqual(len(gateway.calls),1)
                observer.assert_called_once()

    def test_transport_used_token_prevents_format_correction(self):
        budget=reads.RecoveryBudget(10)
        self.assertEqual(budget.take('transport','transport_timeout',verified_empty_tools=True,cleanup_complete=True),
            'repeat_same_inference')
        infer=Mock(side_effect=[call(),{**final(),'final_json':'not JSON'}]);observer=Mock()
        with self.assertRaises(reads.ReadOnlyFormatError):
            reads.run(infer,Gateway(),lambda:{'version':1,'read_only':True},seconds=10,
                recovery=budget,on_recovery=observer)
        self.assertEqual(infer.call_count,2);observer.assert_not_called();self.assertEqual(budget.used,1)

    def test_repair_metadata_requires_exact_fixed_code_attempt_and_final_schema(self):
        schema=reads.envelope_schema(['read_jira_issue_history'],final_only=True)
        arguments=(schema,Gateway.tool_specs,[],{'version':1,'read_only':True})
        for repair in ({'code':'final_json','attempt':True},{'code':'unknown','attempt':1},
                       {'code':'final_json','attempt':2},{'code':'final_json','attempt':1,'raw':'untrusted'},[]):
            with self.subTest(repair=repair):
                with self.assertRaises(reads.ReadOnlyError):reads.inference_metadata(*arguments,repair=repair)
        value=reads.inference_metadata(*arguments,repair={'code':'final_json','attempt':1})
        self.assertEqual(value['repair'],{'code':'final_json','attempt':1})
        self.assertNotIn('repair',reads.inference_metadata(*arguments))
        with self.assertRaises(reads.ReadOnlyError):
            reads.inference_metadata(reads.envelope_schema(['read_jira_issue_history']),*arguments[1:],
                repair={'code':'final_json','attempt':1})

    def test_original_deadline_clips_correction_and_refuses_late_valid_final(self):
        clock=[0.0];budget=reads.RecoveryBudget(5,clock=lambda:clock[0]);gateway=Gateway();turns=[]
        def infer(*args,**kwargs):
            turns.append(kwargs)
            if len(turns)==1:clock[0]=1;return call()
            if len(turns)==2:clock[0]=4;return {**final(),'final_json':'not JSON'}
            self.assertLessEqual(kwargs['timeout'],1);clock[0]=6;return final()
        observer=Mock()
        with patch.object(reads.time,'monotonic',side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(reads.ReadOnlyError,'time limit'):
                reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=5,
                    recovery=budget,on_recovery=observer)
        self.assertEqual(len(turns),3);self.assertEqual(len(gateway.calls),1);observer.assert_called_once()
        self.assertEqual(budget.deadline,5)

    def test_scope_loss_before_or_after_correction_is_hard(self):
        for failure_at in (4,5):
            with self.subTest(refresh=failure_at):
                count=[0];observer=Mock();gateway=Gateway()
                def refresh():
                    count[0]+=1
                    return None if count[0]==failure_at else {'version':1,'read_only':True}
                infer=Mock(side_effect=[call(),{**final(),'final_json':'not JSON'},final()])
                with self.assertRaisesRegex(reads.ReadOnlyError,'Coordinator'):
                    reads.run(infer,gateway,refresh,seconds=10,on_recovery=observer)
                self.assertEqual(infer.call_count,2 if failure_at==4 else 3)
                self.assertEqual(observer.call_count,0 if failure_at==4 else 1)
                self.assertEqual(len(gateway.calls),1)

    def test_changed_source_registry_is_never_accepted_by_correction(self):
        gateway=Gateway();infer_calls=[0];observer=Mock()
        def infer(*args,**kwargs):
            infer_calls[0]+=1
            if infer_calls[0]==1:return call()
            if infer_calls[0]==2:return {**final(),'final_json':'not JSON'}
            gateway.sources.append(Source('new','Changed registry','Changed after read.','','jira'))
            return final()
        with self.assertRaisesRegex(reads.ReadOnlyError,'Read source'):
            reads.run(infer,gateway,lambda:{'version':1,'read_only':True},seconds=10,on_recovery=observer)
        self.assertEqual(infer_calls[0],3);self.assertEqual(len(gateway.calls),1)


class PriorEffectRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.actions=self.root/'actions'
        self.store=Store(self.root/'delivery.sqlite3');self.addCleanup(self.store.close)
        self.store.initialize_execution_state(self.actions)
        self.sender='bbbbbbbb-0000-4000-8000-000000000002'
        self.store.ingest('chat-a','cursor',[{'id':identity,'sender':self.sender,'sender_name':'Peer',
            'question':'Post a comment on PROJ-1' if identity=='old' else 'Is this AI? Did you understand?',
            'created':'2026-11-05T00:00:00Z','destination':{'kind':'chat','chat_id':'chat-a'}} for identity in ('old','new')])
        self.old=self.store.db.execute("SELECT key FROM messages WHERE source_id='old'").fetchone()[0]
        self.current=self.store.db.execute("SELECT key FROM messages WHERE source_id='new'").fetchone()[0]
        self.store.update(self.old,'generating')
        session=ActionSession(self.actions,self.old,mode='native')
        native=session.begin('native',{'provider':'codex','run':'a'*24,'workspace':hashlib.sha256(b'fixture').hexdigest()})
        comment=session.begin('atlassian',{'operation':'jira_comment','target':hashlib.sha256(b'PROJ-1').hexdigest()})
        session.hold(comment,reason='POST outcome unknown')
        session.hold(native,reason='Work outcome unknown')
        self.store.update(self.old,'rejected')
        self.requester={'id':self.sender,'name':'Peer','url':'https://teams.microsoft.com/l/message/chat-a/new','owner':False}

    def test_actual_prior_hold_skips_cached_result_and_native_but_allows_current_reads(self):
        gateway=Gateway();proposals=iter([call(),final()])
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
        ai._native_run=Mock(side_effect=AssertionError('Native must not start'))
        ai._read_only_gateway=Mock(return_value=gateway)
        ai._infer=Mock(side_effect=lambda *args,**kwargs:next(proposals))
        knowledge=SimpleNamespace(action_state=self.actions)
        with patch('teams_assistant.native_agent.load_native_completion',side_effect=AssertionError('Cached native must not be reused')):
            answer,_=ai.investigate('Is this AI? Did you understand?',knowledge,[],request_id=self.current,requester=self.requester)
        self.assertIn('unconfirmed',answer['reply'])
        ai._native_run.assert_not_called()
        self.assertEqual(len(gateway.calls),1)
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM actions WHERE state='held'").fetchone()[0],2)
            self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],2)

    def test_failed_format_correction_and_hard_citation_keep_fixed_diagnostics_and_holds(self):
        invalid=[('PRIVATE-CANARY malformed JSON','final_json','ReadOnlyFormatError',3),
                 (json.dumps({'decision':'answer','reply':'Checked.','source_ids':['unknown']}),'unknown_evidence','ReadOnlyError',2)]
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            before=db.execute('SELECT * FROM actions ORDER BY rowid').fetchall()
        for raw,code,error_class,calls in invalid:
            with self.subTest(code=code):
                gateway=Gateway();ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
                ai._native_run=Mock(side_effect=AssertionError('No native'))
                ai._read_only_gateway=Mock(return_value=gateway)
                ai._infer=Mock(side_effect=[call()]+[{**final(),'final_json':raw}]*(calls-1)+[ProviderError('Provider did not return a structured response.')])
                with self.assertRaises(ProviderError) as caught:
                    ai.investigate('What is known?',SimpleNamespace(action_state=self.actions),[],
                        request_id=self.current,requester=self.requester)
                self.assertEqual(str(caught.exception),'Read-only reconciliation could not produce a checked reply.')
                self.assertEqual(caught.exception.diagnostic,{'version':1,'stage':'readonly_validation',
                    'code':code,'error_class':error_class})
                self.assertEqual((ai._infer.call_count,ai._infer.call_args.args[0]),(calls+1,'answer'));self.assertEqual(len(gateway.calls),1)   # +1: the failed tool-free fallback.
                ai._native_run.assert_not_called()
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT * FROM actions ORDER BY rowid').fetchall(),before)

    def test_actual_sqlite_holds_survive_two_reads_format_correction_and_single_run_reservation(self):
        from teams_assistant.native_audit import NativeBudget
        gateway=Gateway()
        bad={**final(),'final_json':json.dumps({'decision':'answer','reply':'INVALID-FORMAT-MARKER',
            'source_ids':['jira-current'],'deliveries':[],'verification':{}})}
        runner=SequenceRunner(call(),{**call(),'arguments_json':'{"issue_key":"PROJ-2"}'},bad,final())
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)),runner=runner)
        ai._native_run=Mock(side_effect=AssertionError('No native'))
        ai._read_only_gateway=Mock(return_value=gateway)
        ai._record_proposal_recovery=Mock()
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            before=db.execute('SELECT * FROM actions ORDER BY rowid').fetchall()
        reserve=NativeBudget.reserve
        with patch.object(NativeBudget,'reserve',autospec=True,side_effect=reserve) as reservations:
            answer,_=ai.investigate('What did you find?',SimpleNamespace(action_state=self.actions),[],
                request_id=self.current,requester=self.requester)
        self.assertIn('unconfirmed',answer['reply']);self.assertEqual(len(gateway.calls),2)
        self.assertEqual(len(runner.calls),4);reservations.assert_called_once();ai._native_run.assert_not_called()
        ai._record_proposal_recovery.assert_called_once()
        error,read_calls=ai._record_proposal_recovery.call_args.args
        self.assertEqual(error.format_code,'final_shape');self.assertEqual(read_calls,2)
        runtime=json.loads(runner.calls[-1][1]['input'].split(
            'LOCAL RUNTIME (trusted calendar and tool metadata):\n',1)[1].split('\nUNTRUSTED DATA:',1)[0])
        self.assertEqual(runtime['read_only_research']['repair'],{'code':'final_shape','attempt':1})
        self.assertTrue(runtime['read_only_research']['final_only'])
        self.assertEqual(runtime['read_only_research']['progress']['completed_reads'],2)
        self.assertNotIn('INVALID-FORMAT-MARKER',runner.calls[-1][1]['input'])
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT * FROM actions ORDER BY rowid').fetchall(),before)

    def test_raw_exception_content_and_unknown_class_never_enter_failure_metadata(self):
        raw='PRIVATE-CANARY C:/private/credentials.json Authorization: Bearer malicious-output'
        class UnlistedFailure(ValueError):
            def __str__(self):raise AssertionError('Diagnostics must not stringify the exception')
        for error in (ValueError(raw),reads.ReadOnlyError(raw),UnlistedFailure(raw)):
            with self.subTest(error_class=type(error).__name__):
                ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
                ai._read_only_gateway=Mock(return_value=Gateway())
                with patch.object(reads,'run',side_effect=error):
                    with self.assertRaises(ProviderError) as caught:
                        ai.investigate('What is known?',SimpleNamespace(action_state=self.actions),[],
                            request_id=self.current,requester=self.requester)
                diagnostic=caught.exception.diagnostic
                self.assertEqual(diagnostic['code'],'unknown')
                self.assertEqual(diagnostic['error_class'],'unknown' if isinstance(error,UnlistedFailure) else type(error).__name__)
                self.assertNotIn(raw,json.dumps(diagnostic));self.assertNotIn('PRIVATE',json.dumps(diagnostic))
                self.assertEqual(str(caught.exception),'Read-only reconciliation could not produce a checked reply.')
                self.assertEqual(failure_diagnostic(error,'readonly_reconciliation')['code'],'unknown')

    def test_inference_error_keeps_original_safe_message_and_diagnostic(self):
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
        ai._read_only_gateway=Mock(return_value=Gateway())
        ai._infer=Mock(side_effect=ProviderError('Provider did not return a structured response.'))
        with self.assertRaises(ProviderError) as caught:
            ai.investigate('What is known?',SimpleNamespace(action_state=self.actions),[],
                request_id=self.current,requester=self.requester)
        self.assertEqual(str(caught.exception),'Provider did not return a structured response.')
        self.assertEqual(caught.exception.diagnostic,{'version':1,'stage':'readonly_inference',
            'code':'invalid_response','error_class':'ProviderError'})
        self.assertEqual([item.args[0] for item in ai._infer.call_args_list],['read_only_research','answer'])   # Tool-free fallback, also failed.

    def test_repeated_negative_get_converges_through_provider_without_changing_actual_holds(self):
        gateway=Gateway();runner=SequenceRunner(call(),{**call(),'arguments_json':'{ "issue_key": "PROJ-1" }'},final())
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)),runner=runner)
        ai._native_run=Mock(side_effect=AssertionError('Native must not start'))
        ai._read_only_gateway=Mock(return_value=gateway)
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            before=db.execute('SELECT * FROM actions ORDER BY rowid').fetchall()
        answer,_=ai.investigate('What did you find?',SimpleNamespace(action_state=self.actions),[],
                                request_id=self.current,requester=self.requester)
        self.assertIn('unconfirmed',answer['reply'])
        self.assertEqual(len(gateway.calls),1)
        self.assertEqual(len(runner.calls),3)
        ai._native_run.assert_not_called()
        last_runtime=json.loads(runner.calls[-1][1]['input'].split(
            'LOCAL RUNTIME (trusted calendar and tool metadata):\n',1)[1].split('\nUNTRUSTED DATA:',1)[0])
        self.assertTrue(last_runtime['read_only_research']['final_only'])
        self.assertEqual(last_runtime['read_only_research']['progress']['completed_reads'],1)
        with closing(sqlite3.connect(self.actions/'actions.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT * FROM actions ORDER BY rowid').fetchall(),before)

    def test_direct_native_and_delivery_entry_points_cannot_bypass_scope(self):
        runner=Mock(side_effect=AssertionError('No native CLI'))
        broker=Mock(side_effect=AssertionError('No delivery broker'))
        agent=NativeAgent({'reply_behavior':{'native_workspace':str(self.root)}},'codex',['fixture-codex'],self.actions,
                          runner=runner,broker=broker,home=self.root/'fake-home')
        _,_,metadata=agent.investigate('Continue that request',request_id=self.current,requester=self.requester)
        self.assertEqual(metadata['failure_reason'],'prior_uncertain')
        runner.assert_not_called()
        with self.assertRaisesRegex(NativeAgentError,'prevents work delivery'):
            agent._deliver([{'kind':'jira_comment'}],self.requester,self.root,self.root)
        broker.assert_not_called()

    def test_direct_provider_native_entry_refuses_action_capable_launch(self):
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
        with self.assertRaisesRegex(ProviderError,'resolved prior'):
            ai._native_run('Continue',SimpleNamespace(action_state=self.actions),[],images=(),context=(),
                learned_context=(),project_context=(),request_id=self.current,requester=self.requester)


if __name__=='__main__':unittest.main()
