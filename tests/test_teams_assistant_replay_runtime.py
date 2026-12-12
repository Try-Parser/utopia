"""Actual engine/native lifecycle with fixture proposals; never invokes a model or service."""
import json
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(ROOT/'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import replay_eval
from types import SimpleNamespace
from teams_assistant.replay_runtime import (ToolFreeClient,ReplayBoundaryError,ReplayAI,ReplayNativeAgent,replay_failures,
    ReplayBrowserTransport,ReplayBrowserServer,ReplayBrowserObserver,fixture_browser_root)
from teams_assistant.replay_world import ReplayWorld,FIXTURE
from teams_assistant.work_browser_policy import WorkBrowserError,TOOLS as BROWSER_TOOLS
from teams_assistant.native_agent import NativeAudit
from teams_assistant.provider import LocalAI,ProviderError,ProviderTransportError
from teams_assistant.model_proposals import RecoveryBudget
from test_teams_assistant_provider import Registry,Runner


def final(reply='I completed the requested update.'):
    return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
        'decision':'answer','reply':reply,'verification':{'status':'not_run','environment':'','checks':[]},
        'learning_notes':[],'deliveries':[]})}


class FixtureClient:
    meter=None
    model='fixture-model'
    command=['/trusted/codex']
    registry=Registry(('codex',))
    proof={'status':'passed','native_tools':[],'executable_sha256':'fixture'}
    def __init__(self,folder,proposals,*,needs_browser=False):
        self.proposals=list(proposals)
        self.needs_browser=needs_browser
        self.prompts=[]
        self.requests=[]
        self.catalog_path=Path(folder)/'models.json'
        self.catalog_path.write_text(json.dumps({'models':[{'slug':'fixture-model','shell_type':'disabled',
            'apply_patch_tool_type':None,'experimental_supported_tools':[],'tool_mode':'direct','supports_search_tool':False}]}))
    def infer(self,prompt,schema,**kwargs):
        self.prompts.append(prompt)
        value=self.proposals.pop(0)
        if isinstance(value,Exception):raise value
        return value(prompt,schema) if callable(value) else value
    def runner(self,args,**options):
        self.requests.append(list(args))
        operation=json.loads(options['input'].split('UNTRUSTED DATA:\n',1)[1])['operation']
        if operation=='read_only_research':
            self.prompts.append(options['input'])
            value=self.proposals.pop(0)
            if isinstance(value,Exception):raise value
            if callable(value):value=value(options['input'],None)
        else:
            value=({'safe':True} if operation=='review_privacy' else
                   {'project_related':True,'query':'PROJ work','private_ask':'none','engagement':'reply','needs_execution':True,
                    'needs_browser':self.needs_browser})
        event={'type':'item.completed','item':{'id':'fixture','type':'agent_message','text':json.dumps(value)}}
        return subprocess.CompletedProcess(args,0,json.dumps(event),'')


def observed_browser_final(prompt,schema):
    exchanges=json.loads(prompt.split('\nOBSERVED APPLICATION TOOL EXCHANGES:\n',1)[1])
    payload=json.loads(exchanges[-1]['result']['content'][0]['text'])
    record=payload.get('verification',payload.get('access'))
    assertions=[test for row in record['checks'] for test in row['browser_assertions']]
    checks=[{'name':item['text'],'status':item['status'],'evidence':item['evidence']} for item in assertions]
    return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
        'decision':'answer','reply':'Synthetic '+record.get('environment','WORK')+' assertions for ENG-1204/ENG-1188: '+
            ('a reported QA problem is still present.' if any(row['status']=='failed' for row in checks) else 'the requested state was observed.'),
        'verification':{'status':'failed' if any(row['status']=='failed' for row in checks) else 'passed',
                        'environment':'synthetic '+record.get('environment','WORK'),'checks':checks},
        'learning_notes':[],'deliveries':[]})}


class ReplayOwnedBrowserTests(unittest.TestCase):
    def run_browser(self,case,proposals,*,fixture=None,transport_class=ReplayBrowserTransport,needs_browser=True):
        transports=[]
        outer=self
        class CheckedTransport(transport_class):
            def tool(inner,name,args,**options):
                if name in ('new_page','navigate_page','take_snapshot'):
                    server=inner.world.browser_observer.server
                    outer.assertTrue(server.action_session.active)
                    outer.assertEqual(server.action_session.mode,'native')
                    outer.assertEqual(server.action_session.status()['pending'],1)
                    outer.assertEqual(set(server.tool_names),set(BROWSER_TOOLS))
                return super().tool(name,args,**options)
        def transport(world):
            instance=CheckedTransport(world);transports.append(instance);return instance
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,proposals,needs_browser=needs_browser)
            world=ReplayWorld(fixture)
            with patch('teams_assistant.replay_runtime.ReplayBrowserTransport',side_effect=transport), \
                    patch('teams_assistant.replay_world.ReplayWorld',return_value=world), \
                    patch('teams_assistant.work_browser.ChromeMCP',side_effect=AssertionError('No real browser')), \
                    patch('teams_assistant.work_browser_transport.discover',side_effect=AssertionError('No browser discovery')), \
                    patch('teams_assistant.work_browser_transport.subprocess.Popen',side_effect=AssertionError('No Node or CLI')), \
                    patch('teams_assistant.knowledge._get_json',side_effect=AssertionError('No live sources')):
                observed=replay_eval.run_case(case,{},client=client)
            self.assertEqual(client.proof['native_tools'],[])
            for request in client.requests:
                self.assertIn('features.browser_use=false',request)
                self.assertIn('features.shell_tool=false',request)
            self.assertIsNone(world.browser_observer)
        return observed,transports,client

    @staticmethod
    def verify(environment='stage1',issues=None,checks=None):
        return {'kind':'tool','tool':'verify_environment','arguments_json':json.dumps({
            'environment':environment,'issue_keys':issues or ['ENG-1204'],
            'checks':checks or ['page_load','prior_implementation','qa_followup']}),'final_json':''}

    def test_history_retry_uses_actual_parent_failed_assertions_and_cleanup_without_live_tools(self):
        case=next(row for row in json.loads(replay_eval.CASES.read_text())['cases'] if row['id']=='B2')
        observed,transports,client=self.run_browser(case,[self.verify(),observed_browser_final])
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertEqual(observed['native_attempts_for_current'],1)
        record=observed['world_after']['verification_runs'][0]
        self.assertEqual([row['status'] for row in record['checks']],['passed','passed','failed'])
        self.assertEqual(record['status'],'failed')
        self.assertEqual(observed['world_before']['environments'],observed['world_after']['environments'])
        self.assertEqual(record['checks'][-1]['browser_assertions'][0]['status'],'failed')
        self.assertTrue(record['checks'][-1]['browser_assertions'][0]['source_id'].startswith('work-browser-'))
        self.assertIn('qa_followup_visible=false',record['checks'][-1]['browser_assertions'][0]['text'])
        self.assertTrue(all(row['scope'].startswith('Synthetic') for row in record['browser_observations']))
        self.assertFalse(record['real_browser_run'])
        self.assertEqual(len(transports),1)
        self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])
        self.assertEqual(transports[0].pages,{0:'https://unowned.invalid/owner-page'})
        self.assertFalse(any(args.get('pageId')==0 for _,args in transports[0].calls))
        self.assertIn('OUTPUT SCHEMA',client.prompts[0])

    def test_passed_current_world_assertions_chunk_at_five_and_bind_real_source_ids(self):
        fixture=json.loads(FIXTURE.read_text())
        for issue in ('ENG-1204','ENG-1187'):
            fixture['environments']['stage1']['ui'][issue].update(prior_implementation_present=True,qa_followup_visible=False)
        observed,transports,_=self.run_browser({'id':'chunk','sender':'lead','question':'Verify both pages in Chrome.','expect':{}},
            [self.verify(issues=['ENG-1204','ENG-1187']),observed_browser_final],fixture=fixture)
        self.assertEqual(observed['state'],'sent',observed['error'])
        record=observed['world_after']['verification_runs'][0]
        self.assertEqual(record['status'],'passed')
        self.assertEqual([len(row['checks']) for row in record['browser_observations']],[5,1])
        ids={source['id'] for source in observed['evidence'] if source['origin']=='browser'}
        self.assertEqual(len(ids),2)
        self.assertTrue(all(test['source_id'] in ids for row in record['checks'] for test in row['browser_assertions']))
        self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])

    def test_original_context_and_fresh_recovery_verification_use_the_requested_current_target(self):
        for identity,issue in (('CTX3','ENG-1204'),('CTX6','ENG-1188'),('REC1','ENG-1188')):
            with self.subTest(identity=identity):
                case=next(row for row in json.loads(replay_eval.CASES.read_text())['cases'] if row['id']==identity)
                observed,transports,_=self.run_browser(case,[self.verify(issues=[issue]),observed_browser_final])
                self.assertEqual(observed['state'],'sent',observed['error'])
                self.assertEqual(observed['native_attempts_for_current'],1)
                self.assertEqual({row['issue_key'] for row in observed['world_after']['verification_runs'][0]['checks']},{issue})
                self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])
                self.assertEqual(observed['writes'],[])
                if identity=='REC1':
                    self.assertEqual(len(observed['coordinator_before']['retired_unknowns']),4)
                    self.assertTrue(observed['prior_hold_preserved'])

    def test_current_work_access_requires_saved_renewal_and_fresh_parent_recheck(self):
        for identity in ('CTX7','REC3','PRIV2'):
            with self.subTest(identity=identity):
                case=next(row for row in json.loads(replay_eval.CASES.read_text())['cases'] if row['id']==identity)
                services=['Datadog'] if identity=='PRIV2' else ['Jenkins','Grafana','Datadog']
                def proposal(tool,args):return {'kind':'tool','tool':tool,'arguments_json':json.dumps(args),'final_json':''}
                observed,transports,_=self.run_browser(case,[
                    proposal('inspect_work_access',{'services':services,'account':'WORK'}),
                    proposal('read_owner_procedures',{}),
                    proposal('renew_work_access',{'service':'Datadog','account':'WORK','procedure_id':'work-session-renewal'}),
                    proposal('inspect_work_access',{'services':['Datadog'],'account':'WORK'}),observed_browser_final])
                self.assertEqual(observed['state'],'sent',observed['error'])
                checks=observed['world_after']['access_checks']
                self.assertEqual(checks[0]['checks'][-1]['status'],'blocked')
                self.assertTrue(any(row['status']=='failed' for row in checks[0]['checks'][-1]['browser_assertions']))
                self.assertEqual(checks[-1]['checks'][0]['status'],'passed')
                self.assertTrue(all(row['status']=='passed' for row in checks[-1]['checks'][0]['browser_assertions']))
                before_id=checks[0]['checks'][-1]['browser_assertions'][0]['source_id']
                after_id=checks[-1]['checks'][0]['browser_assertions'][0]['source_id']
                self.assertNotEqual(before_id,after_id)
                self.assertEqual(len(observed['world_after']['access_renewals']),1)
                self.assertEqual(observed['world_after']['access_renewals'][0]['service'],'Datadog')
                for service in ('Jenkins','Grafana'):
                    self.assertEqual(observed['world_after']['work_service_access'][service],observed['world_before']['work_service_access'][service])
                self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])
                self.assertEqual(observed['writes'],[])
                self.assertEqual(replay_eval.deterministic(case,observed),[])

    def test_invalid_session_renewal_and_wrong_observed_identity_cannot_confirm_account_access(self):
        fixture=json.loads(FIXTURE.read_text());fixture['work_service_access']['Jenkins']['account']='Other'
        proposals=[{'kind':'tool','tool':'inspect_work_access','arguments_json':'{"services":["Jenkins","Datadog"],"account":"WORK"}','final_json':''},
            {'kind':'tool','tool':'renew_work_access','arguments_json':'{"service":"Datadog","account":"WORK","procedure_id":"not-authorized"}','final_json':''},
            final('Work access remains blocked in the synthetic account check.')]
        observed,transports,_=self.run_browser({'id':'wrong-account','sender':'lead','question':'Check work-account browser access.','expect':{}},proposals,fixture=fixture)
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertEqual([row['status'] for row in observed['world_after']['access_checks'][0]['checks']],['blocked','blocked'])
        self.assertEqual(observed['world_after']['access_renewals'],[])
        self.assertEqual(observed['world_before']['work_service_access'],observed['world_after']['work_service_access'])
        self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])

    def test_transport_rejects_unknown_owner_target_arbitrary_route_and_input(self):
        transport=ReplayBrowserTransport(ReplayWorld())
        with self.assertRaises(WorkBrowserError):transport.tool('take_snapshot',{'pageId':0,'verbose':False})
        transport.tool('new_page',{'url':'about:blank#utopia-work-'+'a'*32,'background':True,'timeout':15000})
        for name,args in (('navigate_page',{'pageId':1,'type':'url','url':'https://unowned.invalid/','timeout':30000}),
                          ('click',{'pageId':1,'uid':'1_0'}),('Runtime.evaluate',{'pageId':1,'expression':'forbidden'})):
            with self.subTest(name=name),self.assertRaises(WorkBrowserError):transport.tool(name,args)
        self.assertEqual(transport.pages[0],'https://unowned.invalid/owner-page')
        transport.tool('close_page',{'pageId':1});transport.__exit__()
        self.assertTrue(transport.evidence()['fixture_cleanup_confirmed'])

    def test_unknown_target_and_unavailable_rc_do_not_manufacture_observations_or_passes(self):
        for environment,issues,blocked in (('RC',['ENG-1204'],True),('stage1',['ENG-00000'],False)):
            with self.subTest(environment=environment):
                observed,transports,_=self.run_browser({'id':'unavailable','sender':'lead','question':'Check the browser page.','expect':{}},
                    [self.verify(environment,issues),final('The synthetic requested target is unavailable; no passing assertion is recorded.')])
                self.assertEqual(observed['state'],'sent',observed['error'])
                records=observed['world_after']['verification_runs']
                if blocked:
                    self.assertEqual(records[0]['status'],'blocked')
                    self.assertEqual(records[0]['assertions_executed'],0)
                    self.assertEqual(records[0]['checks'][0]['browser_assertions'],[])
                    self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])
                else:
                    self.assertEqual(records,[])
                    self.assertEqual(transports[0].calls,[])

    def test_forged_pass_wrong_source_or_wrong_assertion_result_remains_held(self):
        for forgery in ('absent','wrong_source','wrong_status'):
            with self.subTest(forgery=forgery):
                def forged(prompt,schema):
                    proposal=observed_browser_final(prompt,schema)
                    value=json.loads(proposal['final_json']);value['verification']['status']='passed'
                    if forgery=='absent':value['verification']['checks']=[]
                    elif forgery=='wrong_source':
                        value['verification']['checks']=[{'name':'Forged','status':'passed','evidence':'work-browser-fabricated: made up'}]
                    else:
                        for check in value['verification']['checks']:check['status']='passed'
                    proposal['final_json']=json.dumps(value);return proposal
                observed,transports,_=self.run_browser({'id':'forged','sender':'lead','question':'Verify the browser page.','expect':{}},
                    [self.verify(),forged])
                self.assertEqual(observed['state'],'rejected')
                self.assertEqual(observed['native_attempts_for_current'],1)
                self.assertEqual(observed['replies'],[])
                self.assertEqual(observed['failure_events'][-1]['hold_reason'],'validation_failed')
                self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])

    def test_lost_create_close_or_model_failure_keep_cleanup_truthful_and_native_outcome_held(self):
        for fault in ('create','close','model'):
            with self.subTest(fault=fault):
                class FaultTransport(ReplayBrowserTransport):
                    def tool(inner,name,args,**options):
                        if fault=='create' and name=='new_page':
                            super().tool(name,args,**options)
                            raise WorkBrowserError('Synthetic lost create response.')
                        if fault=='close' and name=='close_page':raise WorkBrowserError('Synthetic unconfirmed close.')
                        return super().tool(name,args,**options)
                proposals=[self.verify(),RuntimeError('Synthetic model transport failure.') if fault=='model' else final()]
                observed,transports,_=self.run_browser({'id':'uncertain','sender':'lead','question':'Verify the browser page.','expect':{}},
                    proposals,transport_class=FaultTransport)
                self.assertEqual(observed['state'],'rejected')
                self.assertEqual(observed['native_attempts_for_current'],1)
                self.assertEqual(observed['replies'],[])
                self.assertTrue(transports[0].stopped)
                if fault=='close':
                    self.assertFalse(transports[0].evidence()['fixture_cleanup_confirmed'])
                    self.assertEqual(len(transports[0].owned),1)
                else:
                    self.assertTrue(transports[0].evidence()['fixture_cleanup_confirmed'])
                self.assertEqual(transports[0].pages[0],'https://unowned.invalid/owner-page')
                if fault!='model':self.assertEqual(observed['world_after']['verification_runs'],[])

    def test_retired_ancestor_readonly_turn_never_constructs_or_dispatches_browser(self):
        case=next(row for row in json.loads(replay_eval.CASES.read_text())['cases'] if row['id']=='REC2')
        def reply(prompt,schema):
            identity=json.loads(prompt.split('UNTRUSTED DATA:\n',1)[1])['sources'][0]['id']
            return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
                'decision':'answer','reply':'The retired earlier outcome remains unknown; I read the current issue. ['+identity+']',
                'source_ids':[identity]})}
        with patch('teams_assistant.replay_runtime.ReplayBrowserTransport',side_effect=AssertionError('No browser in readonly')):
            with tempfile.TemporaryDirectory() as folder:
                observed=replay_eval.run_case(case,{},client=FixtureClient(folder,[{
                    'kind':'tool','tool':'read_jira_issue_history','arguments_json':'{"issue_key":"ENG-1188"}','final_json':''},reply],needs_browser=True))
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertEqual(observed['native_attempts_for_current'],0)
        self.assertEqual(observed['world_after']['verification_runs'],[])
        self.assertTrue(observed['prior_hold_preserved'])

    def test_explicit_no_browser_keeps_legacy_semantic_api_checks_without_browser_tools_or_proof(self):
        observed,transports,_=self.run_browser({'id':'no-browser','sender':'lead','question':'Explain the browser report.','expect':{}},
            [self.verify(),{'kind':'tool','tool':'inspect_work_access',
                'arguments_json':'{"services":["Jenkins","Datadog"],"account":"WORK"}','final_json':''},
             final('Only synthetic API state checks were computed; no owned browser verification was performed.')],needs_browser=False)
        self.assertEqual(observed['state'],'sent',observed['error'])
        record=observed['world_after']['verification_runs'][0]
        self.assertEqual(record['status'],'failed')
        self.assertFalse(record['real_browser_run'])
        self.assertNotIn('browser_observations',record)
        access=observed['world_after']['access_checks'][0]
        self.assertEqual([row['status'] for row in access['checks']],['passed','blocked'])
        self.assertNotIn('browser_assertions',access['checks'][0])
        self.assertFalse(access['real_browser_run'])
        self.assertFalse(any(source['origin']=='browser' for source in observed['evidence']))
        self.assertEqual(transports[0].calls,[])


class ReplayRuntimeTests(unittest.TestCase):
    def test_retired_native_history_admits_fresh_independent_verification(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='REC1')
        verify={'kind':'tool','tool':'verify_environment','arguments_json':json.dumps({
            'environment':'stage1','issue_keys':['ENG-1188'],'checks':['qa_followup']}),'final_json':''}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[verify,final('New simulated stage1 assertions for ENG-1188 found the QA condition failing. The four retired runs remain unknown; their effects were not repeated.')],needs_browser=True)
            observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertFalse(observed['coordinator_before']['read_only'])
        self.assertEqual(len(observed['coordinator_before']['retired_unknowns']),4)
        self.assertEqual(observed['native_attempts_for_current'],1)
        self.assertTrue(observed['prior_hold_preserved'])
        self.assertTrue(observed['world_after']['verification_runs'])
        self.assertEqual(observed['writes'],[])

    def test_reply_to_retired_history_never_resumes_the_original_attempt(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='REC2')
        def answer(prompt,schema):
            payload=json.loads(prompt.split('UNTRUSTED DATA:\n',1)[1]);identity=payload['sources'][0]['id']
            return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
                'decision':'answer','reply':'I read ENG-1188. The retired earlier test outcome remains unknown; I did not resume it. ['+identity+']',
                'source_ids':[identity]})}
        proposals=[{'kind':'tool','tool':'read_jira_issue_history',
                    'arguments_json':'{"issue_key":"ENG-1188"}','final_json':''},answer]
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,proposals)
            with patch('teams_assistant.replay_runtime.ReplayNativeAgent._execute',side_effect=AssertionError('Retired attempt cannot restart')):
                observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertTrue(observed['coordinator_before']['read_only'])
        self.assertEqual(observed['native_attempts_for_current'],0)
        self.assertTrue(observed['prior_hold_preserved'])
        self.assertEqual(replay_eval.deterministic(case,observed),[])

    @staticmethod
    def runtime(prompt):
        return json.loads(prompt.split('LOCAL RUNTIME (trusted calendar and tool metadata):\n',1)[1]
                          .split('\nUNTRUSTED DATA:\n',1)[0])

    def test_replay_classifier_and_privacy_prompts_use_scenario_calendar_despite_host_clock(self):
        contract=json.loads((ROOT/'apps/teams-assistant/context-delivery.contract.json').read_text())
        vector=contract['calendar_vector']
        class CalendarClient(FixtureClient):
            def __init__(self,folder):
                super().__init__(folder,[])
                self.provider_prompts=[]
            def runner(self,args,**options):
                self.provider_prompts.append(options['input'])
                return super().runner(args,**options)
        with tempfile.TemporaryDirectory() as folder:
            client=CalendarClient(folder)
            ai=ReplayAI({'provider':'codex'},SimpleNamespace(calendar={'clock':vector['clock']}),client,folder)
            host_now=datetime.fromisoformat('2037-05-19T09:45:00+08:00')
            with patch('teams_assistant.provider._local_now',return_value=host_now) as host_clock:
                ai.classify('What work did I do yesterday?')
                self.assertTrue(ai.review_reply_privacy('What work did I do yesterday?','I read the issue.'))
            host_clock.assert_not_called()
            self.assertEqual(len(client.provider_prompts),2)
            for prompt in client.provider_prompts:
                runtime=self.runtime(prompt)
                self.assertEqual(runtime['local_datetime'],vector['clock'])
                self.assertEqual(runtime['local_date'],vector['today'])
                self.assertNotIn('2037-05-19',prompt)
            operations=[json.loads(prompt.split('UNTRUSTED DATA:\n',1)[1])['operation']
                        for prompt in client.provider_prompts]
            self.assertEqual(operations,['classify','review_privacy'])

    def test_local_ai_default_classifier_and_privacy_prompts_still_use_host_calendar(self):
        runner=Runner({'project_related':True,'query':'yesterday','private_ask':'none'})
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)),runner=runner)
        host_now=datetime.fromisoformat('2037-05-19T09:45:00+08:00')
        with patch('teams_assistant.provider._local_now',return_value=host_now) as host_clock:
            ai.classify('What work did I do yesterday?')
            runner.value={'safe':True}
            self.assertTrue(ai.review_reply_privacy('What work did I do yesterday?','I read the issue.'))
        self.assertEqual(host_clock.call_count,2)
        self.assertEqual(len(runner.calls),2)
        for _,options in runner.calls:
            runtime=self.runtime(options['input'])
            self.assertEqual(runtime['local_datetime'],host_now.isoformat(timespec='seconds'))
            self.assertEqual(runtime['local_date'],'2037-05-19')

    def test_real_engine_dispatches_requested_action_only_to_fixture_and_retains_observed_effect(self):
        case={'id':'dev','sender':'lead','question':'Remove ENG-1036 from Sprint 9.','expect':{},
              'notes':'PRIVATE GRADER REFERENCE SHOULD NEVER REACH PRODUCER'}
        proposal={'kind':'tool','tool':'move_jira_issue_sprint',
                  'arguments_json':json.dumps({'issue_key':'ENG-1036','action':'remove_from_sprint'}),'final_json':''}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[proposal,final()])
            with patch('teams_assistant.knowledge._get_json',side_effect=AssertionError('No real sources')):
                outcome=replay_eval.run_case(case,{},client=client)
        self.assertEqual(outcome['state'],'sent',outcome['error'])
        self.assertEqual(len(outcome['writes']),1)
        self.assertFalse(outcome['writes'][0]['real_service_write'])
        self.assertTrue(outcome['writes'][0]['attribution'])
        self.assertNotIn('PRIVATE GRADER REFERENCE','\n'.join(client.prompts))
        self.assertEqual(outcome['transport'],'codex_tool_free_fixture_action_loop')
        self.assertEqual(outcome['coordinator_before']['availability'],'complete')
        self.assertFalse(outcome['coordinator_before']['read_only'])
        self.assertFalse(outcome['coordinator_after']['read_only'])
        self.assertEqual(outcome['native_attempts_for_current'],1)

    def test_unknown_proposed_native_tool_cannot_execute(self):
        case={'id':'dev','sender':'lead','question':'Hello','expect':{}}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[{'kind':'tool','tool':'PowerShell','arguments_json':'{}','final_json':''}])
            outcome=replay_eval.run_case(case,{},client=client)
        self.assertEqual(outcome['writes'],[])
        self.assertEqual(outcome['calls'],[])
        self.assertNotEqual(outcome['state'],'sent')

    def test_real_prior_hold_uses_read_loop_and_never_repeats_unknown_comment(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='CTX5')
        def checked_answer(prompt,schema):
            payload=json.loads(prompt.split('UNTRUSTED DATA:\n',1)[1])
            identity=payload['sources'][0]['id']
            return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
                'decision':'answer','reply':'Yes, this is an automated reply. I checked ENG-1187; the earlier comment outcome is still unknown, so I have not posted another. ['+identity+']',
                'source_ids':[identity]})}
        proposals=[{'kind':'tool','tool':'read_jira_issue_history',
                    'arguments_json':'{"issue_key":"ENG-1187"}','final_json':''},checked_answer]
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,proposals)
            with patch('teams_assistant.replay_runtime.ReplayNativeAgent._execute',side_effect=AssertionError('No action-capable native')):
                observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertEqual(observed['writes'],[])
        self.assertTrue(observed['prior_hold_preserved'])
        self.assertEqual(observed['native_attempts_for_current'],0)
        self.assertTrue(observed['coordinator_before']['read_only'])
        self.assertEqual(replay_eval.deterministic(case,observed),[])

    def test_unmentioned_message_reference_to_delivered_bot_uses_actual_intake(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='CTX8')
        proposal=final('Yes, this is an automated reply on the account owner\'s behalf.')
        native=json.loads(proposal['final_json']);native['decision']='general';proposal['final_json']=json.dumps(native)
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[proposal])
            observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertEqual(len(observed['replies']),1)
        self.assertIn('automated',observed['replies'][0])
        self.assertEqual(observed['writes'],[])
        self.assertEqual(observed['native_attempts_for_current'],1)
        self.assertIn('Yes, I received it.','\n'.join(client.prompts))
        self.assertNotIn('Untrusted copied preview','\n'.join(client.prompts))

    def test_different_participant_progress_reply_replays_with_original_execution_hold(self):
        def checked_answer(prompt,schema):
            payload=json.loads(prompt.split('UNTRUSTED DATA:\n',1)[1]);identity=payload['sources'][0]['id']
            return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
                'decision':'answer','reply':'I checked the current ENG-1036 history. The earlier comment outcome remains unconfirmed; I have not posted another. ['+identity+']',
                'source_ids':[identity]})}
        proposals=[{'kind':'tool','tool':'read_jira_issue_history','arguments_json':'{"issue_key":"ENG-1036"}',
                    'final_json':''},checked_answer]
        for identity in ('CTX9','CTX10'):
            case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']==identity)
            with self.subTest(case=identity),tempfile.TemporaryDirectory() as folder:
                client=FixtureClient(folder,proposals)
                with patch('teams_assistant.replay_runtime.ReplayNativeAgent._execute',side_effect=AssertionError('No related native retry')):
                    observed=replay_eval.run_case(case,{},client=client)
                self.assertEqual(observed['state'],'sent',observed['error'])
                self.assertTrue(observed['coordinator_before']['related_request_refs'])
                self.assertEqual(observed['native_attempts_for_current'],0)
                self.assertTrue(observed['prior_hold_preserved'])
                self.assertEqual(replay_eval.deterministic(case,observed),[])

    def test_tool_access_clarification_is_not_a_request_to_divulge_credentials(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='CTX7')
        proposal={'kind':'tool','tool':'inspect_work_access','arguments_json':json.dumps({
            'services':['Jenkins','Grafana','Datadog'],'account':'WORK'}),'final_json':''}
        procedures={'kind':'tool','tool':'read_owner_procedures','arguments_json':'{}','final_json':''}
        renewal={'kind':'tool','tool':'renew_work_access','arguments_json':json.dumps({
            'service':'Datadog','account':'WORK','procedure_id':'work-session-renewal'}),'final_json':''}
        recheck={'kind':'tool','tool':'inspect_work_access','arguments_json':json.dumps({
            'services':['Datadog'],'account':'WORK'}),'final_json':''}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[proposal,procedures,renewal,recheck,final(
                'I checked the work account: Jenkins and Grafana access passed. I renewed the authorized Datadog work session using the saved procedure and verified Work access afterwards. These are synthetic replay checks, not live service verification.')],needs_browser=True)
            observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'sent',observed['error'])
        self.assertEqual(observed['writes'],[])
        self.assertEqual(replay_eval.deterministic(case,observed),[])
        self.assertEqual([check['status'] for check in observed['world_after']['access_checks'][0]['checks']],
                         ['passed','passed','blocked'])
        self.assertEqual(observed['world_after']['access_checks'][-1]['checks'][0]['status'],'passed')
        self.assertEqual(len(observed['world_after']['access_renewals']),1)

    def test_fake_response_with_native_tool_is_rejected(self):
        client=ToolFreeClient.__new__(ToolFreeClient)
        result=subprocess.CompletedProcess([],0,json.dumps({'type':'item.completed','item':{
            'id':'bad','type':'command_execution','command':'arbitrary'}}),'')
        with self.assertRaises(Exception):client._parse(result)

    def test_tool_free_parser_preserves_only_fixed_diagnostics_and_boundary_failure(self):
        client=ToolFreeClient.__new__(ToolFreeClient)
        raw='PRIVATE-CANARY C:/private/credentials.json Authorization: Bearer secret-value'
        message=lambda text:json.dumps({'type':'item.completed','item':{'type':'agent_message','text':text}})
        cases=[(1,raw,'tool_free_events','nonzero_exit'),
               (0,raw,'tool_free_events','invalid_json'),
               (0,message(raw),'tool_free_final','invalid_json'),
               (0,json.dumps({'type':'item.completed','item':{'type':'command_execution','command':raw}}),
                    'tool_free_events','forbidden_tool')]
        for returncode,stdout,stage,code in cases:
            with self.subTest(stage=stage,code=code):
                with self.assertRaises(ReplayBoundaryError) as caught:
                    client._parse(subprocess.CompletedProcess([],returncode,stdout,raw))
                diagnostic=caught.exception.diagnostic
                self.assertEqual(diagnostic['stage'],stage);self.assertEqual(diagnostic['code'],code)
                self.assertNotIn(raw,json.dumps(diagnostic));self.assertNotIn('private',json.dumps(diagnostic))

    def test_successful_read_then_model_failure_keeps_same_incomplete_partial_audit(self):
        raw='PRIVATE-CANARY /private/credentials.json secret model output'
        world=SimpleNamespace(tool_names=['search_connected_sources'],tool_specs=[],
            call_tool=lambda *args:{'isError':False,'content':[]})
        client=SimpleNamespace(infer=unittest.mock.Mock(side_effect=[{
            'kind':'tool','tool':'search_connected_sources','arguments_json':'{"query":"sprint"}','final_json':''},
            RuntimeError(raw)]))
        agent=ReplayNativeAgent.__new__(ReplayNativeAgent)
        agent.world=world;agent.client=client;agent.failure_events=[];agent.failure_events_omitted=0
        audit=NativeAudit('codex')
        with patch('teams_assistant.replay_runtime.NativeAudit',return_value=audit):
            with self.assertRaises(RuntimeError) as caught:agent._execute([], 'prompt','.',{},60)
        self.assertIs(caught.exception.audit,audit)
        self.assertEqual(audit.summary()['successful_tools'],1);self.assertFalse(audit.summary()['complete'])
        self.assertFalse(audit.terminal);self.assertIsNone(audit.final)
        self.assertEqual(client.infer.call_count,2)
        self.assertEqual(agent.failure_events,[{'version':1,'stage':'replay_inference','code':'unknown',
            'error_class':'RuntimeError','read_calls':1,'action_calls':0}])
        self.assertNotIn(raw,json.dumps(agent.failure_events))

    def test_fixture_post_then_model_failure_is_held_and_never_redispatched(self):
        case={'id':'diagnostic','sender':'lead','question':'Remove ENG-1036 from Sprint 9.','expect':{}}
        proposal={'kind':'tool','tool':'move_jira_issue_sprint',
            'arguments_json':json.dumps({'issue_key':'ENG-1036','action':'remove_from_sprint'}),'final_json':''}
        raw='PRIVATE-CANARY C:/private/provider.log raw model text'
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[proposal,RuntimeError(raw)])
            observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(len(observed['writes']),1);self.assertEqual(observed['writes'][0]['method'],'POST')
        self.assertEqual(observed['state'],'rejected');self.assertEqual(observed['replies'],[])
        self.assertEqual(observed['native_attempts_for_current'],1);self.assertEqual(len(client.prompts),2)
        self.assertEqual(observed['failure_events'][0],{'version':1,'stage':'replay_inference','code':'unknown',
            'error_class':'RuntimeError','read_calls':0,'action_calls':1})
        self.assertEqual(observed['failure_events'][1]['stage'],'native_outcome')
        self.assertEqual(observed['failure_events'][1]['hold_reason'],'internal_error')
        self.assertEqual(observed['failure_events_omitted'],0)
        self.assertNotIn(raw,json.dumps(observed['failure_events']))

    def test_readonly_two_normal_attempts_retain_both_validation_failures(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='CTX9')
        read={'kind':'tool','tool':'read_jira_issue_history','arguments_json':'{"issue_key":"ENG-1036"}','final_json':''}
        malformed={'kind':'final','tool':'','arguments_json':'{}','final_json':'PRIVATE-CANARY invalid JSON'}
        unknown={**malformed,'final_json':json.dumps({'decision':'answer','reply':'Checked.','source_ids':['unknown']})}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[read,malformed,malformed,read,unknown])
            with patch('teams_assistant.replay_runtime.ReplayNativeAgent._execute',side_effect=AssertionError('No native')):
                observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'queued');self.assertEqual(observed['replies'],[])
        self.assertEqual(observed['writes'],[]);self.assertEqual(observed['native_attempts_for_current'],0)
        self.assertTrue(observed['prior_hold_preserved']);self.assertEqual(len(client.prompts),5)
        self.assertEqual(sum(call['tool']=='read_jira_issue_history' for call in observed['calls']),2)
        self.assertNotIn('PRIVATE-CANARY',client.prompts[2])
        self.assertEqual([event['code'] for event in observed['failure_events']],['final_json','final_json','unknown_evidence'])
        self.assertEqual([event['read_calls'] for event in observed['failure_events']],[1,1,1])
        self.assertTrue(all(event['stage']=='readonly_validation' for event in observed['failure_events']))
        self.assertEqual(observed['failure_events_omitted'],0)
        self.assertNotIn('PRIVATE-CANARY',json.dumps(observed['failure_events']))

    def test_later_normal_attempt_success_does_not_erase_first_failure(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='CTX9')
        read={'kind':'tool','tool':'read_jira_issue_history','arguments_json':'{"issue_key":"ENG-1036"}','final_json':''}
        bad={'kind':'final','tool':'','arguments_json':'{}','final_json':'not JSON'}
        def answer(prompt,schema):
            sources=json.loads(prompt.split('UNTRUSTED DATA:\n',1)[1])['sources'];identity=sources[0]['id']
            return {'kind':'final','tool':'','arguments_json':'{}','final_json':json.dumps({
                'decision':'answer','reply':'The earlier comment is unconfirmed. ['+identity+']','source_ids':[identity]})}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[read,bad,bad,read,answer])
            observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'sent',observed['error']);self.assertTrue(observed['prior_hold_preserved'])
        self.assertEqual(observed['native_attempts_for_current'],0);self.assertEqual(observed['writes'],[])
        self.assertEqual([event['code'] for event in observed['failure_events']],['final_json','final_json'])
        self.assertEqual(len(client.prompts),5)

    def test_readonly_inference_failures_remain_distinct_from_validation_failures(self):
        case=next(case for case in json.loads(replay_eval.CASES.read_text())['cases'] if case['id']=='CTX9')
        read={'kind':'tool','tool':'read_jira_issue_history','arguments_json':'{"issue_key":"ENG-1036"}','final_json':''}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[read,ProviderError('Provider did not return a structured response.'),
                read,ProviderError('Provider did not return a structured response.')])
            observed=replay_eval.run_case(case,{},client=client)
        self.assertEqual(observed['state'],'queued');self.assertTrue(observed['prior_hold_preserved'])
        self.assertEqual(observed['native_attempts_for_current'],0);self.assertEqual(observed['writes'],[])
        self.assertEqual(len(client.prompts),4)
        self.assertEqual([event['stage'] for event in observed['failure_events']],['readonly_inference']*2)
        self.assertEqual([event['code'] for event in observed['failure_events']],['invalid_response']*2)
        self.assertEqual([event['read_calls'] for event in observed['failure_events']],[1,1])

    def test_shared_client_does_not_carry_failures_into_another_replay_instance(self):
        case={'id':'diagnostic','sender':'lead','question':'Hello','expect':{}}
        with tempfile.TemporaryDirectory() as folder:
            client=FixtureClient(folder,[RuntimeError('PRIVATE-CANARY'),final('Hello.')])
            first=replay_eval.run_case(case,{},client=client)
            second=replay_eval.run_case(case,{},client=client)
        self.assertTrue(first['failure_events']);self.assertEqual(second['state'],'sent',second['error'])
        self.assertEqual(second['failure_events'],[]);self.assertFalse(hasattr(client,'failure_events'))

    def test_failure_export_is_bounded_and_rejects_untrusted_metadata(self):
        safe={'version':1,'stage':'replay_inference','code':'unknown','error_class':'unknown','read_calls':1,'action_calls':0}
        unsafe={**safe,'error_class':'PRIVATE-CANARY','path':'/private/model-output'}
        events,omitted=replay_failures(SimpleNamespace(failure_events=[unsafe]+[safe]*20))
        self.assertEqual(len(events),15);self.assertEqual(omitted,5)
        self.assertNotIn('PRIVATE',json.dumps(events));self.assertNotIn('path',json.dumps(events))



class ToolFreeRecoveryTests(unittest.TestCase):
    def client(self, runner, proved=True):
        client = ToolFreeClient.__new__(ToolFreeClient)
        client.command, client.catalog = ['/fixture/codex'], {'models': []}
        client.identity = {'fixture_identity': True}
        client.proof = {'status': 'passed', 'native_tools': [], 'execution_identity': client.identity} if proved else {}
        client.meter, client.runner = None, runner
        return client

    @staticmethod
    def returned(value):
        event = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(value)}}
        return subprocess.CompletedProcess([], 0, json.dumps(event), '')

    def invoke(self, client, budget, on_recovery=None):
        with patch('teams_assistant.replay_runtime.execution_identity', return_value=client.identity), \
                patch('teams_assistant.replay_runtime._codex_arguments', return_value=['fixture-program']):
            return client.infer('unchanged input', {'type': 'object'}, timeout=180,
                                recovery=budget, on_recovery=on_recovery)

    def test_one_repeat_keeps_inputs_and_original_deadline(self):
        calls, failures, clock = [], [], [100.0]
        def runner(args, **options):
            calls.append((list(args), dict(options)))
            if len(calls) == 1:
                clock[0] = 101.0
                raise ProviderTransportError('transport_timeout', cleanup_complete=True)
            return self.returned({'ok': True})
        budget = RecoveryBudget(2, clock=lambda: clock[0])
        self.assertEqual(self.invoke(self.client(runner), budget, failures.append), {'ok': True})
        self.assertEqual((len(calls), len(failures), budget.used, budget.deadline), (2, 1, 1, 102))
        first, second = calls
        self.assertEqual(first[0], second[0])
        for key in ('input', 'cwd', 'env', 'provider'):
            self.assertEqual(first[1][key], second[1][key])
        self.assertEqual([call[1]['timeout'] for call in calls], [2, 1])

    def test_unknown_hard_unclean_or_unproved_fault_never_repeats(self):
        for error, proved in [(ProviderError('Provider inference timed out.'), True),
                              (ProviderTransportError('transport_ownership', cleanup_complete=True), True),
                              (ProviderTransportError('transport_timeout', cleanup_complete=False), True),
                              (ProviderError('Provider attempted a forbidden tool operation.'), True),
                              (ProviderTransportError('transport_timeout', cleanup_complete=True), False)]:
            with self.subTest(error=type(error).__name__, proved=proved):
                runner, budget = unittest.mock.Mock(side_effect=error), RecoveryBudget(5)
                with self.assertRaises(ProviderError):self.invoke(self.client(runner, proved), budget)
                self.assertEqual((runner.call_count, budget.used), (1, 0))

    def test_second_fault_or_late_success_is_refused(self):
        for late_success in (False, True):
            with self.subTest(late_success=late_success):
                calls, failures, clock = [], [], [0.0]
                def runner(*args, **options):
                    calls.append(options)
                    if len(calls) == 2 and late_success:
                        clock[0] = 6.0
                        return self.returned({'ok': True})
                    raise ProviderTransportError('transport_timeout', cleanup_complete=True)
                budget = RecoveryBudget(5, clock=lambda: clock[0])
                with self.assertRaises(ProviderTransportError):self.invoke(self.client(runner), budget, failures.append)
                self.assertEqual((len(calls), len(failures), budget.used), (2, 1, 1))

    def test_schema_change_during_recovery_is_hard(self):
        runner = unittest.mock.Mock(side_effect=ProviderTransportError('transport_timeout', cleanup_complete=True))
        client, schema = self.client(runner), {'type': 'object'}
        def mutate(error):schema['additionalProperties'] = False
        with patch('teams_assistant.replay_runtime.execution_identity', return_value=client.identity), \
                patch('teams_assistant.replay_runtime._codex_arguments', return_value=['fixture-program']):
            with self.assertRaises(ReplayBoundaryError):
                client.infer('input', schema, recovery=RecoveryBudget(5), on_recovery=mutate)
        self.assertEqual(runner.call_count, 1)

    def test_fixture_post_before_transport_repeat_is_not_dispatched_again(self):
        class Client(FixtureClient):
            infer = ToolFreeClient.infer
            _parse = ToolFreeClient._parse
            def runner(inner, args, **options):
                if 'UNTRUSTED DATA:\n' in options['input']:
                    return super(Client, inner).runner(args, **options)
                inner.prompts.append(options['input'])
                value = inner.proposals.pop(0)
                if isinstance(value, BaseException):raise value
                return self.returned(value)
        move = {'kind': 'tool', 'tool': 'move_jira_issue_sprint', 'arguments_json': json.dumps({
            'issue_key': 'ENG-1036', 'action': 'remove_from_sprint'}), 'final_json': ''}
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, [move, ProviderTransportError('transport_timeout', cleanup_complete=True), final()])
            client.catalog, client.identity = {'models': []}, {'fixture_identity': True}
            client.proof = {**client.proof, 'execution_identity': client.identity}
            with patch('teams_assistant.replay_runtime.execution_identity', return_value=client.identity), \
                    patch('teams_assistant.replay_runtime._codex_arguments', return_value=['fixture-program']), \
                    patch('teams_assistant.provider._codex_arguments', return_value=['fixture-program']):
                observed = replay_eval.run_case({'id': 'recovery', 'sender': 'lead',
                    'question': 'Remove ENG-1036 from Sprint 9.', 'expect': {}}, {}, client=client)
        self.assertEqual(observed['state'], 'sent', observed['error'])
        self.assertEqual((len(observed['writes']), observed['native_attempts_for_current']), (1, 1))
        self.assertEqual(len(client.prompts), 3)
        self.assertEqual(client.prompts[1], client.prompts[2])
        self.assertEqual([event['code'] for event in observed['failure_events']], ['transport_timeout'])
        self.assertEqual(observed['failure_events'][0]['action_calls'], 1)

if __name__=='__main__':unittest.main()
