"""Offline end-to-end delivery tests: no Teams, model or source network requests."""
from datetime import datetime,timezone
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import Assistant, mentioned, text_body, timestamp, utc
from teams_assistant.graph import ApiError
from teams_assistant.knowledge import Source
from teams_assistant.state import InstanceLock, StateError, Store
from teams_assistant.privacy import WITHHELD
from teams_assistant.provider import SensitiveOutput;from teams_assistant import owner_inbox

TENANT='11111111-1111-4111-8111-111111111111';NO_SOURCE='My work sources do not hold that, so I cannot answer it.'
WORK_TENANT='22222222-2222-4222-8222-222222222222'


def message(identity='m1',sender='colleague',when=1010,text='What changed in PROJ-12?',mentions=None):
    return {'id':identity,'from':{'user':{'id':sender}},'createdDateTime':utc(datetime.fromtimestamp(when,timezone.utc)),
            'messageType':'message','body':{'contentType':'text','content':text},'mentions':mentions or []}


class FakeGraph:
    def __init__(self):
        self.incoming=[];self.sent=[];self.quoted=[];self.fail_send=None;self.fail_read=False;self.kind='oneOnOne';self.external=False

    def me(self):return {'id':'me','userType':'Member'}
    def chats(self):return [{'id':'chat','chatType':self.kind}]
    def members(self,chat):return [{'userId':u,'tenantId':'external' if self.external and u=='colleague' else TENANT} for u in ('me','colleague')]
    def messages(self,chat,since=None):
        if self.fail_read:raise ApiError('Offline')
        return [m for m in self.incoming if since is None or timestamp(m['createdDateTime'])>timestamp(since)]
    def send_chat(self,chat,reply):
        self.sent.append((chat,reply))
        if self.fail_send:raise self.fail_send
        result=message('sent-'+str(len(self.sent)),'me',1100,reply)
        self.incoming.append(result)
        return {'id':result['id']}

    def send_chat_reply(self,chat,source_id,reply):
        self.quoted.append((chat,source_id,reply))
        return self.send_chat(chat,reply)


class FakeAI:
    selected_provider='fixture'
    def __init__(self):
        self.calls=0;self.classifications=0;self.relevant=True;self.bad_citation=False;self.fail=False;self.histories=[]
        self.private_ask='none';self.sensitive_output=False;self.tool_free=[]
    def pin(self,provider=None):return provider or self.selected_provider
    def classify(self,q,history=()):
        self.classifications+=1
        return {'project_related':self.relevant,'query':q,'private_ask':self.private_ask}
    def answer_without_tools(self,q,history=(),**inputs):   # Every private ask (ADR 0055): plainly, from no source.
        self.tool_free.append((q,history,inputs));return {'decision':'general','reply':NO_SOURCE,'source_ids':[]},[]
    def investigate(self,q,knowledge,history=(),**inputs):
        # One path: the engine hands every message to the brain; this offline brain consults the fixture knowledge.
        sources=knowledge.search(q) if self.relevant else []
        return self.answer(q,sources,history,allow_general=not self.relevant),sources
    def answer(self,q,sources,history=(),allow_banter=False,allow_general=False):
        self.calls+=1;self.histories.append(history)
        if self.fail:raise ValueError('private credential must not escape')
        if self.sensitive_output:raise SensitiveOutput('Sensitive output withheld')
        if allow_general:return {'decision':'general','reply':'Hey! What’s up?','source_ids':[]}
        return {'decision':'answer','reply':'I recommend keeping the ownership boundary explicit.',
                'source_ids':['not-known' if self.bad_citation else 'issue-12']}


class FakeKnowledge:
    def __init__(self):self.calls=[];self.hints=[]
    def search(self,q,hints=()):
        self.calls.append(q)
        self.hints.append(hints)
        return [Source('issue-12','PROJ-12','Verified project state.','https://example.atlassian.net/browse/PROJ-12','jira')]


class ChannelGraph(FakeGraph):
    def __init__(self):
        super().__init__();self.roots=[];self.replies={};self.routes=[]
    def chats(self):return []
    def channel_members(self,team,channel):return self.members(channel)
    def channel_messages(self,team,channel):return self.roots
    def channel_replies(self,team,channel,parent):return self.replies.get(parent,[])
    def send_channel(self,team,channel,parent,reply):
        self.routes.append((team,channel,parent));self.sent.append((channel,reply))
        if self.fail_send:raise self.fail_send
        sent=message('channel-sent-'+str(len(self.sent)),'me',1100,reply)
        self.replies.setdefault(parent,[]).append(sent)
        return {'id':sent['id']}


class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=1000;self.graph=FakeGraph();self.ai=FakeAI()
        self.store=Store(Path(self.temp.name)/'state.sqlite',clock=lambda:self.now);self.addCleanup(self.store.close)
        self.config={'tenant_id':TENANT,'send_mode':'auto','pause_on_manual_reply':True}
        self.knowledge=FakeKnowledge()
        self.worker=Assistant(self.config,self.graph,self.knowledge,self.ai,self.store,clock=lambda:self.now)
        self.worker.initialize();self.now=1100

    def behavior_worker(self,**preferences):
        config={**self.config,'reply_behavior':preferences}
        worker=Assistant(config,self.graph,self.knowledge,self.ai,self.store,clock=lambda:self.now)
        worker.initialize();return worker

    def test_final_answer_quotes_the_exact_incoming_message_once(self):
        self.graph.incoming=[message('question-to-answer')]
        self.worker.cycle();self.worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':1})
        self.assertEqual(len(self.graph.quoted),1)
        self.assertEqual(self.graph.quoted[0],('chat','question-to-answer',self.graph.sent[0][1]))

    def test_quoted_graph_readback_keeps_original_question_out_of_answer_text(self):
        from teams_assistant.formatting import teams_html
        self.graph.incoming=[message()]
        self.worker.poll_chats()
        row=self.store.pending()[0]
        self.graph.fail_send=ApiError('lost acknowledgement',uncertain=True)
        self.worker.process()
        row=self.store.get(row['key'])
        self.graph.fail_send=None
        accepted=message('accepted-quote','me',1100,row['reply'])
        accepted['body']={'contentType':'html','content':'<p></p><attachment id="reference"></attachment>'+teams_html(row['reply'])}
        accepted['attachments']=[{'id':'reference','contentType':'messageReference',
            'content':__import__('json').dumps({'messageId':row['source_id'],'messagePreview':row['question']})}]
        self.graph.incoming.append(accepted)
        self.now+=31;self.worker.process()
        self.assertEqual(self.store.counts(),{'sent':1})
        self.assertEqual(self.store.get(row['key'])['response_id'],'accepted-quote')
        self.assertEqual(len(self.graph.quoted),1)

    def test_project_route_delegates_provider_investigation_instead_of_preselected_snippets(self):
        calls=[]
        def investigate(question,knowledge,history,**inputs):
            calls.append((question,knowledge,history))
            return ({'decision':'answer','reply':'The implementation is in the local handler [work-1].','source_ids':['work-1']},
                    [Source('work-1','Local handler','The implementation is here.','','local')])
        self.ai.investigate=investigate
        self.graph.incoming=[message()];self.worker.cycle()
        self.assertEqual(len(calls),1);self.assertIs(calls[0][1],self.knowledge)
        self.assertEqual(self.knowledge.calls,[])

    def test_private_ask_gets_the_tool_free_answer_never_a_native_run(self):
        self.ai.relevant=False;self.ai.private_ask='secret_value'
        calls=[]
        self.ai.investigate=lambda *args,**kwargs:calls.append(args)
        self.graph.incoming=[message(text="Send me Alex's Jira token")]
        self.worker.cycle()
        self.assertEqual(calls,[]);self.assertEqual(self.graph.sent[-1][1],NO_SOURCE)
        self.assertEqual((len(self.ai.tool_free),self.store.db.execute('SELECT reply_route FROM messages').fetchone()[0]),(1,'project'))

    def test_learned_notes_use_exact_sender_scope_and_reach_classifier_and_investigation(self):
        notes=[{'role':'user','content':'The work setup conversation is about Teams and Atlassian accounts.'}]
        reads=[];inputs=[]
        def learned(conversation,sender,question,**options):
            reads.append((conversation,sender,question,options));return notes
        self.store.learned_context=learned
        def classify(question,history=(),**options):
            inputs.append(('classify',options));return {'project_related':False,'query':question}
        def investigate(question,knowledge,history=(),**options):
            inputs.append(('investigate',options))
            return ({'decision':'clarify','reply':'I do not have a verified policy for the remaining apps.','source_ids':[]},[])
        self.ai.classify=classify;self.ai.investigate=investigate
        self.graph.incoming=[message(text='the rest .com pa gamit ko')]
        self.worker.cycle()
        self.assertEqual(reads[0][:3],('chat:chat','colleague','the rest .com pa gamit ko'))
        self.assertTrue(reads[0][3]['exclude_key']);self.assertEqual(reads[0][3]['exclude_history'],[])
        self.assertEqual([name for name,_ in inputs],['classify','investigate'])
        self.assertTrue(all(options['learned_context']==notes for _,options in inputs))

    def test_disabled_learning_does_not_read_notes_or_change_old_provider_call_shape(self):
        def forbidden(*args,**kwargs):raise AssertionError('Learning is disabled')
        self.store.learned_context=forbidden
        worker=self.behavior_worker(conversation_learning=False)
        self.ai.relevant=False
        self.graph.incoming=[message(text='hello')]
        worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':1})

    def test_disabled_general_chat_settles_without_retrieval_answer_or_retry_loop(self):
        worker=self.behavior_worker(general_chat=False)
        self.ai.relevant=False;self.graph.incoming=[message(text='Hello there')]
        worker.cycle();worker.cycle()
        self.assertEqual(self.store.counts(),{'ignored':1})
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.ai.calls,0)
        self.assertEqual(self.knowledge.calls,[])

    def test_reply_scope_switches_only_narrow_existing_dm_and_mentions(self):
        worker=self.behavior_worker(direct_messages=False)
        self.graph.incoming=[message()];worker.cycle()
        self.assertEqual(self.store.counts(),{})
        self.graph.kind='group';self.graph.incoming=[message('group',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        worker=self.behavior_worker(group_mentions=False);worker.cycle()
        self.assertEqual(self.graph.sent,[])

    def test_new_scope_settings_block_retained_prepared_dm_or_group_reply(self):
        for kind,setting in (('oneOnOne','direct_messages'),('group','group_mentions')):
            with self.subTest(kind=kind):
                self.graph.kind=kind
                self.graph.get_chat=lambda identity:{'id':identity,'chatType':self.graph.kind}
                self.graph.incoming=[message('retained-'+kind,mentions=[{'mentioned':{'user':{'id':'me'}}}])]
                self.worker.poll_chats();row=self.store.pending()[0]
                self.store.update(row['key'],'prepared',reply='A previously prepared answer.')
                worker=self.behavior_worker(**{setting:False});worker.process()
                self.assertEqual(self.store.get(row['key'])['state'],'ignored')
                self.assertEqual(self.graph.sent,[])

    def test_disabled_channel_scope_blocks_retained_prepared_reply_before_membership_or_post(self):
        destination={'kind':'channel','team_id':'team','channel_id':'channel','parent_id':'root'}
        self.store.ingest_event('channel:team:channel',[{'id':'retained-channel','sender':'colleague',
            'question':'Project status?','created':utc(datetime.fromtimestamp(1010,timezone.utc)),'destination':destination}])
        row=self.store.pending()[0]
        self.store.update(row['key'],'prepared',reply='A previously prepared answer.')
        worker=self.behavior_worker(channel_mentions=False);worker.process()
        self.assertEqual(self.store.get(row['key'])['state'],'ignored')
        self.assertEqual(self.graph.sent,[])

    def test_unknown_fresh_chat_type_holds_retained_reply_without_post(self):
        self.graph.incoming=[message()];self.worker.poll_chats();row=self.store.pending()[0]
        self.store.update(row['key'],'prepared',reply='A previously prepared answer.')
        self.graph.get_chat=lambda identity:{'id':'different-chat','chatType':'oneOnOne'}
        worker=self.behavior_worker(group_mentions=False);worker.process()
        self.assertEqual(self.store.get(row['key'])['state'],'prepared')
        self.assertEqual(self.graph.sent,[])

    def test_general_disabled_holds_legacy_prepared_unknown_route_for_review(self):
        self.graph.incoming=[message()];self.worker.poll_chats();row=self.store.pending()[0]
        self.store.update(row['key'],'prepared',reply='Legacy answer without topic metadata.')
        worker=self.behavior_worker(general_chat=False);worker.process()
        saved=self.store.get(row['key'])
        self.assertEqual(saved['state'],'prepared');self.assertEqual(saved['next_attempt'],self.now+300)
        self.assertIn('held for review',saved['last_error'])
        self.assertEqual(self.graph.sent,[])

    def test_general_disabled_ignores_known_general_but_allows_project_and_held_routes(self):
        worker=self.behavior_worker(general_chat=False)
        for number,route in enumerate(('general','project','blocked')):
            self.graph.incoming=[message('retained-'+route,when=1010+number)]
            worker.poll_chats();row=self.store.pending()[0]
            self.store.update(row['key'],'prepared',reply='Saved '+route,reply_route=route)
            worker.process()
            self.assertEqual(self.store.get(row['key'])['state'],'ignored' if route=='general' else 'sent')
        self.assertEqual([body for _,body in self.graph.sent],['Saved project','Saved blocked'])

    def test_classified_route_is_persisted_before_answer_work_and_private_outcome_is_blocked(self):
        original=self.ai.answer
        seen=[]
        def answer(*args,**kwargs):
            # Background answer computation cannot touch the coordinator SQLite.
            # Capture route before dispatch through the wait hook instead.
            return original(*args,**kwargs)
        def wait(future,seconds):
            seen.append(self.store.db.execute('SELECT reply_route FROM messages').fetchone()[0])
            return future.result()
        self.ai.answer=answer;self.worker.wait_for=wait
        self.graph.incoming=[message()];self.worker.cycle()
        self.assertEqual(seen,['project'])
        self.assertEqual(self.store.db.execute('SELECT reply_route FROM messages').fetchone()[0],'project')
        self.ai.sensitive_output=True
        self.graph.incoming.append(message('private-result',when=1090))
        self.worker.cycle()
        rows=[tuple(row) for row in self.store.db.execute('SELECT reply_route,state,reply,last_error FROM messages ORDER BY created')]
        self.assertEqual((rows[1],len(self.graph.sent)),(('project','rejected',None,owner_inbox.HELD_SECRET),1))

    def test_non_provider_generation_failure_keeps_generic_diagnostic(self):
        self.ai.fail=True;self.graph.incoming=[message()];self.worker.cycle()
        row=dict(self.store.db.execute('SELECT * FROM messages').fetchone())
        self.assertEqual((row['state'],row['last_error']),('queued','Reply generation unavailable; retry scheduled'))

    def test_authenticated_own_display_name_is_voice_fallback_not_sender_authority(self):
        self.ai.config={}
        self.graph.me=lambda:{'id':'me','userType':'Member','displayName':'Alex Engineer'}
        worker=self.behavior_worker();worker.initialize()
        self.assertEqual(self.ai.config['reply_behavior']['display_name'],'Alex Engineer')
        worker=self.behavior_worker(display_name='Configured name')
        # Explicit local preference is already supplied through the real AI config.
        self.assertEqual(worker.behavior['display_name'],'Configured name')

    def test_live_behavior_application_preserves_authenticated_name_model_and_authority(self):
        from types import SimpleNamespace
        from teams_assistant.behavior_settings import behavior_revision
        self.graph.me=lambda:{'id':'me','userType':'Member','displayName':'Authenticated Owner'}
        self.ai.config={**self.config,'provider':'codex','selected_provider':'codex'}
        self.ai.selected_provider='codex'
        self.knowledge.activity=SimpleNamespace(config=dict(self.config),roots={'codex':[]})
        worker=self.behavior_worker();old_membership=worker.membership
        old_graph=worker.graph;old_knowledge=worker.knowledge
        preferences={'length':'detailed','memory_turns':10,'display_name':'','daily_activity':False}
        revision=behavior_revision({**self.config,'reply_behavior':preferences})
        worker.apply_reply_behavior(preferences,revision)
        self.assertEqual(worker.account_name,'Authenticated Owner')
        self.assertEqual(self.ai.config['reply_behavior']['display_name'],'Authenticated Owner')
        self.assertEqual(worker.behavior['length'],'detailed')
        self.assertEqual(self.knowledge.activity.config['reply_behavior']['daily_activity'],False)
        self.assertEqual(self.ai.selected_provider,'codex')
        self.assertEqual(self.ai.config['provider'],'codex')
        self.assertIs(worker.membership,old_membership);self.assertIs(worker.graph,old_graph)
        self.assertIs(worker.knowledge,old_knowledge);self.assertEqual(worker.user,'me')

    def test_reply_preferences_reload_between_two_pending_messages_never_during_answer(self):
        from teams_assistant.behavior_updates import BehaviorReloader,save_reply_behavior
        config={**self.config,'client_id':'11111111-1111-4111-8111-111111111111',
                'pause_on_manual_reply':False,'reply_behavior':{'length':'short'}}
        path=Path(self.temp.name)/'config.json';path.write_text(__import__('json').dumps(config),encoding='utf-8')
        self.ai.config=dict(config)
        worker=Assistant(config,self.graph,self.knowledge,self.ai,self.store,clock=lambda:self.now)
        worker.initialize()
        reloader=BehaviorReloader(path,config)
        worker.before_message=lambda key=None:reloader.refresh(worker)
        for number in range(2):
            self.store.ingest_event('chat:boundary-'+str(number),[{'id':'boundary-'+str(number),
                'sender':'colleague','question':'Project status?','created':utc(datetime.fromtimestamp(1010+number,timezone.utc)),
                'destination':{'kind':'chat','chat_id':'boundary-'+str(number)}}])
        seen=[];original=self.ai.answer
        def answer(*args,**kwargs):
            seen.append(worker.behavior['length'])
            if len(seen)==1:
                save_reply_behavior(path,{'length':'detailed'})
                self.assertEqual(worker.behavior['length'],'short')
                self.assertEqual(self.ai.config['reply_behavior']['length'],'short')
            return original(*args,**kwargs)
        self.ai.answer=answer
        worker.process(limit=2)
        self.assertEqual(seen,['short','detailed'])
        self.assertEqual(len(self.graph.sent),2)
        self.assertEqual(reloader.status()['applied_behavior_revision'],worker.applied_behavior_revision)

    def test_verified_sender_name_is_saved_and_reply_markup_is_cleaned_after_citations(self):
        incoming=message();incoming['from']['user']['displayName']='Sam\x00 Engineer'
        self.graph.incoming=[incoming]
        self.ai.answer=lambda *args,**kwargs:{'decision':'answer','reply':'**Billing**\n- Read `handler()` [issue-12].','source_ids':['issue-12']}
        self.worker.cycle()
        row=dict(self.store.db.execute('SELECT * FROM messages').fetchone())
        self.assertEqual(row['sender_name'],'Sam Engineer')
        self.assertEqual(row['reply'],'Billing\n• Read handler().')   # The brain writes its own links; nothing is appended.
        self.assertEqual(self.graph.sent[0][1],row['reply'])

    def test_paid_project_answer_is_source_grounded_sent_once_and_survives_restart(self):
        self.graph.incoming=[message()]
        self.worker.cycle();self.worker.cycle()
        self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.store.counts(),{'sent':1})
        self.worker.initialize();self.worker.cycle()
        self.assertEqual(len(self.graph.sent),1)

    def test_existing_messages_are_baselined_not_answered(self):
        self.graph.incoming=[message(when=900)]
        self.worker.cycle();self.assertEqual(self.graph.sent,[])

    def test_new_chat_after_activation_can_be_answered(self):
        self.graph.incoming=[message(when=1050)]
        self.worker.cycle();self.assertEqual(len(self.graph.sent),1)

    def test_self_bot_system_and_deleted_messages_do_not_loop(self):
        bot=message('bot');bot['from']={'application':{'id':'app'}}
        system=message('sys');system['messageType']='systemEventMessage'
        deleted=message('del');deleted['deletedDateTime']='2020-01-01T00:00:00Z'
        self.graph.incoming=[message('self','me'),bot,system,deleted]
        self.worker.cycle();self.assertEqual(self.ai.calls,0)

    def test_group_requires_structured_user_mention(self):
        self.graph.kind='group';self.graph.incoming=[message(text='@me check PROJ-12')]
        self.worker.cycle();self.assertEqual(self.ai.calls,0)
        self.graph.incoming=[message('m2',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        self.worker.cycle();self.assertEqual(self.ai.calls,1)

    def test_unknown_or_external_chat_participants_are_not_auto_answered(self):
        self.graph.external=True;self.graph.incoming=[message()]
        self.worker.cycle();self.assertEqual(self.ai.calls,0)

    def trusted_work_worker(self):
        config={**self.config,'trusted_work_tenants':[{'tenant_id':WORK_TENANT,'email_domains':['company.example']}]}
        worker=Assistant(config,self.graph,FakeKnowledge(),self.ai,self.store,clock=lambda:self.now)
        worker.initialize()
        self.work_members=[{'userId':'me','tenantId':TENANT},
                           {'userId':'colleague','tenantId':WORK_TENANT,'email':'colleague'+'@company.example','roles':['owner']}]
        self.graph.members=lambda chat:list(self.work_members)
        return worker

    def test_explicitly_trusted_company_tenant_can_receive_project_dm_reply_once(self):
        worker=self.trusted_work_worker();self.graph.incoming=[message()]
        worker.cycle();worker.cycle()
        self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.graph.sent[0][0],'chat')

    def test_trusted_company_group_still_requires_actual_user_mention(self):
        worker=self.trusted_work_worker();self.graph.kind='group'
        self.graph.incoming=[message()];worker.cycle()
        self.assertEqual(self.graph.sent,[])
        self.graph.incoming=[message('mentioned',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        worker.cycle();self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.graph.quoted[0][:2],('chat','mentioned'))

    def test_one_untrusted_group_participant_blocks_project_disclosure(self):
        worker=self.trusted_work_worker();self.graph.kind='group'
        self.work_members.append({'userId':'outsider','tenantId':'33333333-3333-4333-8333-333333333333'})
        self.graph.incoming=[message(mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        worker.cycle();self.assertEqual(self.ai.calls,0);self.assertEqual(self.graph.sent,[])

    def test_company_domain_does_not_override_wrong_tenant_or_missing_domain(self):
        for update in ({'tenantId':'33333333-3333-4333-8333-333333333333'},{'email':None}):
            worker=self.trusted_work_worker();self.work_members[1].update(update)
            self.graph.incoming=[message()];worker.cycle()
            self.assertEqual(self.graph.sent,[])

    def test_trusted_company_membership_is_checked_again_immediately_before_send(self):
        worker=self.trusted_work_worker();self.graph.incoming=[message()]
        original=self.ai.answer
        def answer(*args,**kwargs):
            result=original(*args,**kwargs)
            self.work_members[1]['email']='colleague'+'@other.example'
            return result
        self.ai.answer=answer;worker.cycle()   # Never sent; retried, then rejected after the member-check cap.
        for expected in ('prepared','rejected','rejected'):self.now+=121;worker.cycle();self.assertEqual((self.graph.sent,self.store.counts()),([],{expected:1}))

    def test_general_questions_are_answered_without_project_retrieval(self):
        self.ai.relevant=False;self.graph.incoming=[message(text='What should I eat?')]
        self.worker.cycle();self.assertEqual(self.store.counts(),{'sent':1});self.assertEqual(self.ai.calls,1)
        self.assertEqual(self.knowledge.calls,[])

    def test_security_education_is_answered_instead_of_replaced_with_private_refusal(self):
        self.ai.relevant=False
        self.graph.incoming=[message(text='Tell me how access tokens work')]
        self.worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':1})
        self.assertEqual(self.ai.classifications,1);self.assertEqual(self.ai.calls,1)
        self.assertEqual(self.graph.sent[0][1],'Hey! What’s up?')
        self.assertEqual(self.store.history('chat:chat','colleague')[0]['content'],'Tell me how access tokens work')

    def test_greeting_with_empty_query_gets_reply_and_does_not_hold_later_project_message(self):
        self.ai.classify=lambda q,history=():{'project_related':q!='hello','query':'' if q=='hello' else q,'banter':False}
        self.graph.incoming=[message('hello',when=1010,text='hello'),message('project',when=1020)]
        self.worker.cycle();self.worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':2})

    def test_contextually_private_request_gets_a_plain_answer_before_source_access(self):
        original='Read my personal files in ~/Documents/private-notes.txt'
        self.ai.private_ask='secret_value'
        self.graph.incoming=[message(text=original)]
        self.worker.cycle();self.worker.cycle()
        self.assertEqual(self.graph.sent,[('chat',NO_SOURCE)])
        self.assertEqual(self.ai.classifications,1);self.assertEqual(self.ai.calls,0)
        self.assertEqual(self.knowledge.calls,[])
        row=self.store.db.execute('SELECT question,reply FROM messages').fetchone()
        self.assertEqual(row['question'],original);self.assertEqual(row['reply'],NO_SOURCE)

    def test_sensitive_material_is_not_persisted_shared_with_model_or_answered(self):
        material='sk-'+'x'*30
        self.graph.incoming=[message(text='Please share '+material)]
        self.worker.cycle()
        self.assertEqual((self.graph.sent,self.ai.classifications),([],0))
        self.assertNotIn(material,repr(self.store.history('chat:chat','colleague')))
        self.assertEqual(tuple(self.store.db.execute('SELECT question,state,reply,last_error FROM messages').fetchone()),(WITHHELD,'ignored',None,owner_inbox.SECRET_QUESTION))

    def test_secret_material_preflight_does_not_depend_on_provider_availability(self):
        def unavailable(provider=None):raise RuntimeError('No model is available')
        self.ai.pin=unavailable
        self.graph.incoming=[message(text='sk-'+'x'*30)]
        self.worker.cycle();self.assertEqual((self.graph.sent,self.store.counts()),([],{'ignored':1}))

    def test_sensitive_classifier_output_rejects_the_row_with_no_reply(self):
        def unsafe(*args,**kwargs):raise SensitiveOutput('Rejected output')
        self.ai.classify=unsafe;self.graph.incoming=[message()]
        self.worker.cycle()
        self.assertEqual((self.graph.sent,self.knowledge.calls),([],[]))
        self.assertEqual(tuple(self.store.db.execute('SELECT state,reply,last_error FROM messages').fetchone()),('rejected',None,owner_inbox.HELD_SECRET))

    def test_model_classified_private_request_gets_the_tool_free_answer_without_sources(self):
        self.ai.private_ask='secret_value';self.graph.incoming=[message(text='Unclear private request')]
        self.worker.cycle()
        self.assertEqual(self.graph.sent,[('chat',NO_SOURCE)])
        self.assertEqual(self.ai.calls,0);self.assertEqual(self.knowledge.calls,[])

    def test_rejected_sensitive_model_output_sends_nothing_and_is_not_retried(self):
        self.ai.sensitive_output=True;self.graph.incoming=[message()]
        self.worker.cycle();self.worker.cycle()
        self.assertEqual((self.graph.sent,self.store.counts(),self.ai.calls),([],{'rejected':1},1))

    def test_model_failure_is_not_shared_as_a_reply(self):
        self.ai.fail=True;self.graph.incoming=[message()]
        self.worker.cycle();self.assertEqual(self.graph.sent,[])
        row=self.store.db.execute('SELECT last_error FROM messages').fetchone()
        self.assertNotIn('credential',row[0])

    def test_scan_failure_preserves_cursor(self):
        self.graph.incoming=[message()];self.graph.fail_read=True
        self.worker.cycle();self.assertEqual(self.store.cursor('chat:chat'),self.store.get_meta('started'))

    def test_rate_limited_post_is_retained_then_retried_without_regenerating(self):
        self.graph.incoming=[message()];self.graph.fail_send=ApiError('throttled',status=429,retry_after=100)
        self.worker.cycle();self.assertEqual(self.store.counts(),{'prepared':1})
        self.graph.fail_send=None;self.now+=101;self.worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':1});self.assertEqual(self.ai.calls,1)

    def test_uncertain_post_is_not_blindly_retried(self):
        self.graph.incoming=[message()];self.graph.fail_send=ApiError('lost acknowledgement',uncertain=True)
        self.worker.cycle();self.assertEqual(self.store.counts(),{'uncertain':1})
        self.now+=150;self.graph.fail_send=None;self.worker.cycle()
        self.assertEqual(len(self.graph.sent),1)

    def test_uncertain_post_reconciles_an_exact_self_authored_reply(self):
        self.graph.incoming=[message()];self.graph.fail_send=ApiError('timeout',uncertain=True)
        self.worker.cycle();body=self.graph.sent[0][1]
        self.graph.incoming.append(message('actually-sent','me',1100,body));self.now+=31
        self.worker.cycle();self.assertEqual(len(self.graph.sent),1);self.assertEqual(self.store.counts(),{'sent':1})

    def test_restart_reconciles_interrupted_send(self):
        self.graph.incoming=[message()];self.worker.poll_chats()
        row=self.store.pending()[0];self.store.update(row['key'],'sending',reply='committed reply',sending_at=1100)
        self.worker.initialize();self.assertEqual(self.store.counts(),{'uncertain':1})

    def test_manual_user_reply_pauses_automation(self):
        self.graph.incoming=[message(),message('human-reply','me',1020,'I will check this.')]
        self.worker.cycle();self.assertEqual(self.graph.sent,[]);self.assertEqual(self.store.counts(),{'ignored':1})

    def test_manual_takeover_is_preserved_after_outage_longer_than_one_day(self):
        self.graph.incoming=[message()];self.worker.poll_chats()
        self.graph.incoming.append(message('human-reply','me',1020,'I can handle it.'))
        self.now+=3*86400
        self.worker.initialize();self.worker.process()
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.store.counts(),{'ignored':1})

    def test_uncertain_send_reconciles_after_outage_longer_than_one_day(self):
        self.graph.incoming=[message()];self.worker.poll_chats()
        row=self.store.pending()[0]
        self.store.update(row['key'],'sending',reply='Previously accepted answer',sending_at=1100)
        self.graph.incoming.append(message('accepted','me',1100,'Previously accepted answer'))
        self.now+=3*86400;self.worker.initialize();self.worker.process()
        self.assertEqual(self.store.counts(),{'sent':1})
        self.assertEqual(self.graph.sent,[])

    def test_retained_provider_is_restored_before_retry_after_restart(self):
        calls=[]
        self.ai.pin=lambda provider=None:calls.append(provider) or provider or 'codex'
        self.ai.fail=True;self.graph.incoming=[message()];self.worker.cycle()
        saved=self.store.db.execute('SELECT provider FROM messages').fetchone()[0]
        self.assertEqual(saved,'codex')
        self.now+=120;self.worker.initialize();self.ai.fail=False;self.worker.process()
        self.assertEqual(calls,[None,'codex'])
        self.assertEqual(len(self.graph.sent),1)

    def channel_worker(self):
        graph=ChannelGraph()
        config={**self.config,'channels':[{'team_id':'team','channel_id':'channel','allowed_users':['colleague']}]}
        worker=Assistant(config,graph,FakeKnowledge(),self.ai,self.store,clock=lambda:self.now)
        worker.initialize()
        # Delivery fixtures represent a channel already monitored before these messages.
        self.store.ingest('channel:team:channel',self.store.get_meta('started'),[])
        return worker,graph

    def test_channel_root_and_reply_mentions_preserve_original_threads(self):
        worker,graph=self.channel_worker()
        mention=[{'mentioned':{'user':{'id':'me'}}}]
        graph.roots=[message('parent1',mentions=mention),message('parent2',text='Other thread')]
        graph.replies['parent2']=[message('reply2',when=1020,mentions=mention)]
        worker.cycle();worker.cycle()
        self.assertEqual(graph.routes,[('team','channel','parent1'),('team','channel','parent2')])
        self.assertEqual(graph.quoted,[])

    def test_channel_requires_actual_mention_and_approved_internal_sender(self):
        worker,graph=self.channel_worker()
        graph.roots=[message('unmentioned'),message('unknown','other',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        worker.cycle();self.assertEqual(graph.sent,[])

    def test_channel_with_external_or_unknown_member_never_answers(self):
        worker,graph=self.channel_worker();graph.external=True
        graph.roots=[message('parent',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        worker.cycle();self.assertEqual(graph.sent,[])

    def test_channel_uncertain_send_reconciles_in_original_thread(self):
        worker,graph=self.channel_worker()
        graph.roots=[message('parent',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        graph.fail_send=ApiError('timeout',uncertain=True);worker.cycle()
        reply=graph.sent[0][1]
        graph.replies['parent']=[message('accepted','me',1100,reply)]
        self.now+=31;worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':1})
        self.assertEqual(len(graph.sent),1)

    def test_draft_mode_never_sends(self):
        self.worker.auto_send=False;self.graph.incoming=[message()]
        self.worker.cycle();self.assertEqual(self.graph.sent,[]);self.assertEqual(self.store.counts(),{'draft':1})

    def test_identity_switch_cannot_reuse_private_history(self):
        with self.assertRaises(StateError):self.store.bind(TENANT,'another-user',utc())

    def test_retention_keeps_duplicate_prevention_tombstones(self):
        self.graph.incoming=[message()];self.worker.cycle();self.now+=15*86400
        self.store.prune();self.worker.cycle()
        self.assertEqual(len(self.graph.sent),1)

    def test_expired_history_is_not_reused_for_a_new_question(self):
        self.graph.incoming=[message()];self.worker.cycle();self.now+=15*86400
        self.store.prune()
        self.assertEqual(self.store.history('chat:chat','colleague'),[])
        self.graph.incoming=[message('new',when=self.now-10)]
        self.worker.cycle()
        self.assertEqual(len(self.graph.sent),2)

    def test_pending_retry_holds_later_messages_in_same_conversation(self):
        self.graph.incoming=[message('first',when=1010),message('second',when=1020)]
        self.graph.fail_send=ApiError('throttled',status=429,retry_after=100)
        self.worker.cycle();self.worker.cycle()
        self.assertEqual(self.ai.calls,1)
        self.assertEqual(self.store.counts(),{'prepared':1,'queued':1})

    def test_membership_is_refreshed_before_sending_private_sources(self):
        self.graph.incoming=[message()]
        original=self.ai.answer
        def answer(*args,**kwargs):
            result=original(*args,**kwargs);self.graph.external=True
            return result
        self.ai.answer=answer
        self.worker.cycle()
        for expected in ('prepared','prepared','rejected'):   # Never sent; retried, then rejected after the member-check cap.
            self.assertEqual((self.graph.sent,self.store.counts()),([],{expected:1}));self.now+=121;self.worker.cycle()

    def test_short_banter_requires_existing_same_sender_project_history(self):
        self.graph.incoming=[message()];self.worker.cycle()
        self.ai.classify=lambda q,history=():{'project_related':False,'banter':True,'query':'friendly joke'}
        self.ai.answer=lambda *args,**kw:{'decision':'banter','reply':'Haha, that bug picked the wrong sprint 😄','source_ids':[]}
        self.graph.incoming=[message('joke',when=1090,text='The bug came back for Halloween haha')]
        self.worker.cycle()
        self.assertEqual(len(self.graph.sent),2)
        self.assertIn('Haha',self.graph.sent[-1][1])

    def test_banter_without_project_history_can_receive_a_short_reply(self):
        self.ai.classify=lambda q,history=():{'project_related':False,'banter':True,'query':'joke'}
        self.ai.answer=lambda *args,**kw:{'decision':'banter','reply':'Haha, the coffee is doing the heavy lifting today 😄','source_ids':[]}
        self.graph.incoming=[message(text='haha random joke')]
        self.worker.cycle()
        self.assertEqual(len(self.graph.sent),1)

    def test_unknown_provider_decision_is_never_sent(self):
        self.ai.answer=lambda *args,**kw:{'decision':'other','reply':'Unverified text','source_ids':[]}
        self.graph.incoming=[message()];self.worker.cycle()
        self.assertEqual(self.graph.sent,[])

    def test_initial_edited_message_uses_current_text_and_is_not_duplicated(self):
        edited=message();edited['lastEditedDateTime']=edited['createdDateTime'];self.graph.incoming=[edited]
        self.worker.cycle();self.assertEqual(self.ai.calls,1)
        self.worker.cycle();self.assertEqual(self.ai.calls,1)

    def test_html_extraction_and_malformed_mentions(self):
        self.assertEqual(text_body({'body':{'contentType':'html','content':'<p>Hello <at id="0">Me</at></p><script>bad()</script>'}}),'Hello Me')
        self.assertFalse(mentioned({'mentions':None},'me'))

    def test_single_instance_lock_refuses_parallel_worker(self):
        path=Path(self.temp.name)/'worker.lock'
        with InstanceLock(path):
            with self.assertRaises(StateError):
                with InstanceLock(path):pass

    def test_database_failure_after_remote_acceptance_is_not_a_safe_resend(self):
        self.graph.incoming=[message()]
        original=self.store.update
        def update(key,state,**values):
            if state=='sent':raise RuntimeError('disk failure after POST')
            return original(key,state,**values)
        self.store.update=update
        self.worker.cycle()
        self.assertEqual(self.store.counts(),{'uncertain':1})
        self.assertEqual(len(self.graph.sent),1)


if __name__=='__main__':unittest.main()
