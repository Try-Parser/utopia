"""Real coordinator/broker ledger integration with fake native CLIs and fake work services."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from urllib.request import Request, urlopen

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(ROOT/'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.knowledge import Knowledge
from teams_assistant.provider import LocalAI
from teams_assistant.provider import NativeWithheld, BrainUnavailable
from teams_assistant.action_state import ActionSession, discard_native_completion
from teams_assistant.atlassian_actions import WriteFailed
from teams_assistant.native_agent import NativeAgentError
from teams_assistant.investigation import Investigation
from test_teams_assistant_provider import Registry
from test_teams_assistant_native_agent import Runner, final, fresh_listing, no_connections, no_overrides, passing_self_check
import test_teams_assistant_native_guarded as guarded
from test_teams_assistant_atlassian_actions import FakeAtlassian


class CallbackRunner(Runner):
    def __init__(self,callback):
        super().__init__(final(status='not_run',reply='The work request was inspected.'),tools=False)
        self.callback=callback

    def __call__(self,args,**kwargs):
        self.callback(args,kwargs)
        return super().__call__(args,**kwargs)


class SharedSessionTests(unittest.TestCase):
    def setUp(self):
        guarded.GuardedNativeTests.setUp(self)
        self.remote=FakeAtlassian()
        self.config={'provider':'claude','atlassian':{'base_url':'https://example.atlassian.net','projects':['ENG']},
            'reply_behavior':{'native_workspace':str(self.project.parent),'native_watched_repositories':[]}}
        self.knowledge=Knowledge(self.config,transport=self.remote.get,action_state=self.private)
        self.knowledge._credentials=lambda:('https://example.atlassian.net',{'Authorization':'Basic fixture','Accept':'application/json'})
        self.knowledge.atlassian_writer=self.remote.write
        self.knowledge.ticket_history=lambda *args:()
        self.request='fixture-message'
        self.knowledge.bind_requester(self.request,'Fixture Coworker','https://teams.microsoft.com/l/message/chat/1')
        fresh_listing(self.private)
        self.servers=[]

    def ai(self,runner):
        ai=LocalAI(self.config,registry=Registry(),native_runner=runner,native_options={
            'self_check':passing_self_check,'broker':guarded.FakeBroker,'procedures':lambda *a,**k:[],
            'home':self.home,'memory_taint':self.base/'taint.json','connection_check':no_connections,
            'connection_overrides':no_overrides,'execution_reader':guarded.no_prior_execution})
        original=ai._tool_server
        def capture(*args):
            server=original(*args)
            self.servers.append(server)
            return server
        ai._tool_server=capture
        return ai

    def investigate(self,ai):
        return ai.investigate('Please comment on ENG-1',self.knowledge,request_id=self.request,
            requester={'id':'fixture-coworker','name':'Fixture Coworker',
                       'url':'https://teams.microsoft.com/l/message/chat/1','owner':False})

    def test_default_work_tools_do_not_reserve_the_request_before_native_start(self):
        runner=Runner(final(status='not_run',reply='The work request was inspected.'),tools=False)
        ai=self.ai(runner)
        answer,_=self.investigate(ai)
        self.assertEqual(answer['reply'],'The work request was inspected.')
        self.assertEqual(len(runner.calls),1)
        with sqlite3.connect(self.private/'actions.sqlite3') as db:
            self.assertEqual(db.execute('SELECT mode FROM attempts').fetchall(),[('native',)])
            self.assertEqual(db.execute('SELECT kind,state FROM actions ORDER BY ordinal').fetchall(),[('native','completed')])
        self.investigate(ai)
        self.assertEqual(len(runner.calls),1)
        self.assertEqual(len(self.servers),1)

    def test_proven_prestart_codex_sandbox_failure_allows_claude_on_next_retry(self):
        self.config['provider']='auto'
        runner=Runner(final(status='not_run',reply='The work request was inspected.'),tools=False)
        ai=self.ai(runner)
        ai.credit_probe=lambda *args:{'state':'available','resets_at':None}
        ai.codex_policy=lambda *args:{'ok':True,'missing_denies':[]}
        ai.native_options['self_check']=lambda *args,**kwargs:{'ok':False}
        with self.assertRaises(BrainUnavailable):
            self.investigate(ai)
        self.assertEqual(runner.calls,[])
        self.assertEqual(ai.selected_provider,'codex')
        self.investigate(ai)
        self.assertEqual(len(runner.calls),1)
        self.assertEqual(runner.calls[0][1]['provider'],'claude')

    def test_poststart_codex_failure_never_switches_to_claude_or_repeats_work(self):
        self.config['provider']='auto'
        started=[]
        def fail(args,options):
            started.append(options['provider'])
            raise NativeAgentError('Native execution timed out; its local child tree was stopped.')
        ai=self.ai(CallbackRunner(fail))
        ai.credit_probe=lambda *args:{'state':'available','resets_at':None}
        ai.codex_policy=lambda *args:{'ok':True,'missing_denies':[]}
        for _ in range(2):
            with self.assertRaises(NativeWithheld):
                self.investigate(ai)
        self.assertEqual(started,['codex'])

    def rpc(self,name,arguments,*,url=None,token=None):
        server=self.servers[0]
        payload={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments}}
        request=Request(url or server.url,data=json.dumps(payload).encode(),method='POST',
                        headers={'Content-Type':'application/json','Authorization':'Bearer '+(token or server.token)})
        with urlopen(request,timeout=5) as response:
            return json.load(response)

    def test_native_and_real_broker_write_share_one_session_and_retries_do_not_repeat_it(self):
        def write(args,options):
            result=self.rpc('add_jira_comment',{'issue_key':'ENG-1','body':'Fixture work note.'})
            self.assertFalse(result['result'].get('isError',False))
        runner=CallbackRunner(write)
        ai=self.ai(runner)
        self.investigate(ai)
        with sqlite3.connect(self.private/'actions.sqlite3') as db:
            self.assertEqual(db.execute('SELECT mode FROM attempts').fetchall(),[('native',)])
            self.assertEqual(db.execute('SELECT kind,state FROM actions ORDER BY ordinal').fetchall(),
                             [('native','completed'),('atlassian','completed')])
        self.assertEqual(len(self.remote.comments),1)
        self.assertIn('Requested by Fixture Coworker',json.dumps(self.remote.comments[0]))
        self.assertFalse(discard_native_completion(self.private,self.request))
        self.investigate(ai)
        self.assertEqual(len(runner.calls),1)
        self.assertEqual(len(self.remote.comments),1)

    def test_interrupted_broker_write_stays_held_without_reexecuting_native_work(self):
        original=self.remote.write
        def uncertain(*args):
            original(*args)
            raise WriteFailed('Fixture response outcome unknown')
        self.knowledge.atlassian_writer=uncertain
        attempts=[]
        def write(args,options):
            attempts.append(1)
            result=self.rpc('add_jira_comment',{'issue_key':'ENG-1','body':'Fixture work note.'})
            self.assertTrue(result['result']['isError'])
            raise NativeAgentError('Native execution timed out; its local child tree was stopped.')
        ai=self.ai(CallbackRunner(write))
        for _ in range(2):
            with self.assertRaises(NativeWithheld):
                self.investigate(ai)
        self.assertEqual(attempts,[1])
        self.assertEqual(len(self.remote.comments),1)
        with sqlite3.connect(self.private/'actions.sqlite3') as db:
            self.assertEqual(db.execute('SELECT kind,state FROM actions ORDER BY ordinal').fetchall(),
                             [('native','held'),('atlassian','held')])

    def test_foreign_or_controlled_sessions_cannot_be_attached_to_native_tools(self):
        server=Investigation(self.knowledge)
        foreign=ActionSession(self.private,'other-message',mode='native')
        controlled=ActionSession(self.private,self.request)
        for session in (foreign,controlled):
            with self.subTest(mode=session.mode),self.assertRaises(ValueError):
                server.bind_request('Please comment',self.request,session=session)

    def test_historical_controlled_attempt_is_not_deleted_or_replayed(self):
        old=ActionSession(self.private,self.request)
        old.begin('atlassian',{'operation':'jira_comment','target':'a'*64})
        runner=Runner(final(status='not_run'),tools=False)
        with self.assertRaises(NativeWithheld):
            self.investigate(self.ai(runner))
        self.assertEqual(runner.calls,[])
        with sqlite3.connect(self.private/'actions.sqlite3') as db:
            self.assertEqual(db.execute('SELECT kind,state FROM actions').fetchall(),[('atlassian','pending')])

    def test_guarded_codex_uses_the_trusted_http_tool_server_without_exposing_token_in_argv(self):
        self.config['provider']='codex'
        self.config['reply_behavior']['code_edits']=True
        self.config['reply_behavior']['work_folders']=[str(self.project)]
        captured={}
        def work(args,options):
            captured['args']=list(args)
            captured['token']=options['env']['UTOPIA_WORK_TOKEN']
            url_argument=next(value for value in args if value.startswith('mcp_servers.utopia_work.url='))
            url=json.loads(url_argument.split('=',1)[1])
            result=self.rpc('add_jira_comment',{'issue_key':'ENG-1','body':'Codex fixture note.'},
                            url=url,token=captured['token'])
            self.assertFalse(result['result'].get('isError',False))
            self.assertNotIn('edit_work_file',self.servers[0].tool_names)
        runner=CallbackRunner(work)
        ai=self.ai(runner)
        ai.codex_policy=lambda *args:{'ok':True,'missing_denies':[]}
        self.investigate(ai)
        args=captured['args']
        self.assertNotIn(captured['token'],json.dumps(args))
        self.assertIn('mcp_servers.utopia_work.bearer_token_env_var="UTOPIA_WORK_TOKEN"',args)
        self.assertGreater(args.index('mcp_servers.utopia_work.bearer_token_env_var="UTOPIA_WORK_TOKEN"'),args.index('mcp_servers={}'))
        self.assertTrue(any(value.startswith('shell_environment_policy.exclude=') and '*TOKEN*' in value for value in args))
        self.assertEqual(len(self.remote.comments),1)
        self.investigate(ai)
        self.assertEqual(len(runner.calls),1)
        self.assertEqual(len(self.remote.comments),1)
