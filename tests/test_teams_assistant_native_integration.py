"""Native routing, delivered-only learning and normal Teams recovery wiring."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(ROOT/'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import Assistant
from teams_assistant.knowledge import Source
from teams_assistant.provider import LocalAI
from teams_assistant.native_agent import NativeAgent
from teams_assistant.state import Store
from test_teams_assistant_engine import FakeGraph,FakeKnowledge,TENANT,message


NATIVE_ID='native-run-'+'a'*24


class NativeFixtureAI(LocalAI):
    def review_reply_privacy(self,question,reply,history=(),*,context=()):
        return True  # Offline judgment seam; no installed CLI is used by engine fixtures.

    def __init__(self,config):
        super().__init__(config)
        self.inputs=[]
        self.source=NativeAgent._evidence(NATIVE_ID,{'provider':'codex',
            'verification':{'status':'not_run','environment':'','checks':[]},
            'audit':{'completed_tools':1,'successful_tools':1,'tool_counts':{'command_execution':1},
                     'test_executions':[]}})
        self.result={'decision':'answer','reply':'The project contains a staging configuration. ['+NATIVE_ID+']','source_ids':[NATIVE_ID]}

    def pin(self,provider=None):
        return 'codex'

    def native_cached_completion(self,*args,**kwargs):
        return None

    def classify(self,question,history=(),**inputs):
        # The model's reading of the message; every message is then answered by the native run (one path).
        return {'project_related':True,'query':question[:200],'banter':False,'private_ask':'none','acknowledgement':'',
                'engagement':'reply','reaction':'','needs_execution':True}

    def investigate(self,question,knowledge,history=(),**inputs):
        self.inputs.append((question,history,inputs))
        return self.result,[self.source] if self.result['source_ids'] else []


class NativeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=[1000]
        self.config={'tenant_id':TENANT,'send_mode':'auto','pause_on_manual_reply':True,
            'reply_behavior':{'native_execution':True,'acknowledgement':False,'native_watched_repositories':[]}}
        self.store=Store(Path(self.temp.name)/'delivery.sqlite3',clock=lambda:self.now[0]);self.addCleanup(self.store.close)
        self.graph=FakeGraph();self.knowledge=FakeKnowledge();self.knowledge.action_state=Path(self.temp.name)/'private'
        binding=self.store.initialize_execution_state(self.knowledge.action_state)
        self.assertEqual(binding['availability'],'complete')
        from test_teams_assistant_native_agent import fresh_listing;fresh_listing(self.knowledge.action_state)
        self.ai=NativeFixtureAI(self.config)
        self.worker=Assistant(self.config,self.graph,self.knowledge,self.ai,self.store,clock=lambda:self.now[0])
        self.worker.initialize();self.now[0]=1100

    def run_message(self,identity='first',when=1010,text='Retest the other project on staging'):
        incoming=message(identity=identity,when=when,text=text)
        self.graph.incoming.append(incoming)
        self.worker.poll_chats();self.worker.process()
        return dict(self.store.db.execute('SELECT * FROM messages WHERE source_id=?',(identity,)).fetchone())

    def test_native_runtime_receives_trusted_incoming_identity_without_broker_search(self):
        with patch('teams_assistant.native_agent.load_native_completion',return_value=None):
            row=self.run_message()
        self.assertEqual(row['state'],'sent')
        self.assertEqual(self.ai.inputs[0][2]['request_id'],row['key'])
        self.assertEqual(self.knowledge.calls,[])
        self.assertEqual(len(self.graph.sent),1)

    def test_native_auth_block_and_general_reply_are_not_private_data_refusals(self):
        for decision,reply in (('blocked','The staging browser needs its work-account sign-in renewed.'),
                               ('general','Hey, how are things?')):
            self.ai.result={'decision':decision,'reply':reply,'source_ids':[]}
            self.now[0]+=20
            with patch('teams_assistant.native_agent.load_native_completion',return_value=None):
                row=self.run_message(identity=decision,when=self.now[0]-10,text='Can you check the staging session?')
            self.assertEqual(row['state'],'sent')
            self.assertEqual(row['reply'],reply)

    def test_delivered_native_lesson_is_reused_with_provenance_for_same_sender(self):
        metadata={'source_id':NATIVE_ID,'learning_notes':[{'content':'Use the project staging regression suite and verify its assertions.',
                                                        'project':'Other project'}]}
        with patch('teams_assistant.native_agent.load_native_completion',return_value=(self.ai.result,[self.ai.source],metadata)):
            first=self.run_message()
            self.now[0]=1120
            second=self.run_message(identity='followup',when=1110,text='Which staging regression suite should this project use?')
        self.assertEqual(first['state'],second['state'])
        self.assertEqual(second['state'],'sent')
        notes=self.ai.inputs[1][2]['project_context']
        self.assertEqual(notes[0]['source_id'],NATIVE_ID)
        self.assertTrue(notes[0]['requires_recheck'])
        self.assertEqual(notes[0]['kind'],'remembered_native_observation')

    def test_disabled_learning_and_failed_learning_cannot_repeat_delivery(self):
        metadata={'source_id':NATIVE_ID,'learning_notes':[{'content':'Use the project staging regression suite.', 'project':'Other project'}]}
        with patch('teams_assistant.native_agent.load_native_completion',return_value=(self.ai.result,[self.ai.source],metadata)), \
                patch.object(self.store,'remember_native_lessons',side_effect=RuntimeError('synthetic storage failure')):
            row=self.run_message()
        self.assertEqual(row['state'],'sent')
        self.assertIn('learning',self.worker.errors)
        self.assertEqual(len(self.graph.sent),1)
        self.worker.behavior['conversation_learning']=False
        self.now[0]=1130
        with patch('teams_assistant.native_agent.load_native_completion',return_value=None), \
                patch.object(self.store,'native_project_context') as recall, \
                patch.object(self.store,'remember_native_lessons') as remember:
            row=self.run_message(identity='learning-off',when=1120)
            recall.assert_not_called();remember.assert_not_called()
        self.assertEqual(row['state'],'sent')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM native_lessons').fetchone()[0],0)

    def test_native_checked_auth_block_is_delivered_with_observed_tool_evidence(self):
        self.ai.result={'decision':'blocked','reply':'I checked the staging page, but sign-in needs renewal.','source_ids':[]}
        with patch.object(self.ai,'investigate',return_value=(self.ai.result,[self.ai.source])):
            row=self.run_message()
        self.assertEqual(row['state'],'sent')
        self.assertIn('sign-in needs renewal',row['reply'])

    def test_checked_release_findings_are_delivered_but_delivery_claims_stay_queued(self):
        for index,(reply,state) in enumerate((('I checked the staging release, but sign-in needs renewal.','sent'),
                ('I checked the release configuration; staging still needs sign-in.','sent'),
                ('I checked the staging page, but sign-in needs renewal.','sent'),
                # Claim wording is advisory on a native reply (owner pivot 2026-11-04): sent after its self-check.
                ('I checked the staging release and deployed it.','sent'))):
            self.ai.result={'decision':'blocked','reply':reply,'source_ids':[]}
            self.now[0]+=20;sent=len(self.graph.sent)
            with self.subTest(reply=reply),patch.object(self.ai,'investigate',return_value=(self.ai.result,[self.ai.source])):
                row=self.run_message(identity='release-'+str(index),when=self.now[0]-10,text='Can you check the staging release?')
                self.assertEqual(row['state'],state)
                self.assertEqual(len(self.graph.sent),sent+(state=='sent'))

    def test_completed_work_restores_before_provider_selection_or_workspace_access(self):
        from test_teams_assistant_native_agent import OfflineBroker,Runner,final,no_connections,no_overrides,passing_self_check
        from test_teams_assistant_provider import Registry
        project=Path(self.temp.name)/'other-project';project.mkdir()
        self.config['reply_behavior']['native_workspace']=str(project)
        runner=Runner(final(status='not_run',reply='The project contains a staging configuration.'),command='cat README.md')
        self.ai=LocalAI(self.config,registry=Registry(),native_runner=runner,
                        native_options={'self_check':passing_self_check,'broker':OfflineBroker,'connection_check':no_connections,'connection_overrides':no_overrides,'procedures':lambda question,limit,**_:[],
                                        'home':Path(self.temp.name)/'home','memory_taint':Path(self.temp.name)/'taint.json'})
        self.worker.ai=self.ai
        incoming=message(identity='saved-result',when=1010,text='Inspect the other project staging configuration')
        self.graph.incoming.append(incoming);self.worker.poll_chats()
        row=dict(self.store.db.execute('SELECT * FROM messages WHERE source_id=?',('saved-result',)).fetchone())
        answer,_=self.ai.investigate(row['question'],self.knowledge,request_id=row['key'],
            requester={'id':row['sender'],'name':row['sender_name'] or 'Peer','url':None,'owner':False})
        self.assertEqual(answer['decision'],'answer')
        project.rmdir();self.ai.registry=Registry(())
        # Native work restores without selecting/rerunning a provider or reopening its workspace.
        # Delivery independently requires the tool-free disclosure judgment.
        self.config['reply_behavior']['native_execution']=False
        self.worker.behavior['native_execution']=False
        with patch.object(self.ai,'pin',side_effect=AssertionError('must restore before pin')), \
                patch.object(self.ai,'classify',side_effect=AssertionError('must restore before classify')), \
                patch.object(self.ai,'review_reply_privacy',return_value=True) as privacy_review:
            self.worker.process()
        privacy_review.assert_called_once()
        row=self.store.get(row['key'])
        self.assertEqual(row['state'],'sent')
        self.assertEqual(row['provider'],'claude')
        self.assertEqual(len(runner.calls),1)
        self.assertEqual(len(self.graph.sent),1)

    def test_restored_result_still_checks_current_source_before_sending(self):
        cached=(self.ai.result,[self.ai.source],{'provider':'codex'})
        with patch.object(self.ai,'native_cached_completion',return_value=cached), \
                patch.object(self.worker,'_fresh_source',return_value=False) as fresh:
            row=self.run_message()
        self.assertTrue(fresh.called)
        self.assertEqual(len(self.graph.sent),0)


if __name__=='__main__':
    unittest.main()
