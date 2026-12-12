"""Authenticated mention coverage and safe new-source bootstrap without networks."""
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.chat_policy import chat_policy
from teams_assistant.engine import Assistant,utc
from teams_assistant.graph import ApiError
from teams_assistant.state import Store
from teams_assistant.webhooks import WebhookRuntime
from test_teams_assistant_engine import FakeKnowledge,TENANT,message
from test_teams_assistant_media import MediaGraph,MediaChannelGraph,MediaAI

MENTION=[{'mentioned':{'user':{'id':'me'}}}]
DEST={'kind':'chat','chat_id':'chat'}


class Catalog:
    def __init__(self,entries=()):self.entries=list(entries);self.calls=[]
    def refresh(self,enabled=False,force=False):
        self.calls.append((enabled,force))
        return self.entries if enabled else []
    def status(self):return {'state':'checked','eligible_channels':len(self.entries)}


class MentionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=[1000]
        self.store=Store(Path(self.temp.name)/'delivery.sqlite3',clock=lambda:self.now[0])
        self.addCleanup(self.store.close)
        self.graph=MediaGraph();self.graph.kind='meeting';self.ai=MediaAI()
        self.config={'tenant_id':TENANT,'send_mode':'auto','pause_on_manual_reply':True,
                     'reply_behavior':{'acknowledgement':False}}
        self.worker=self.make_worker()
        self.now[0]=1100

    def make_worker(self,graph=None,config=None):
        worker=Assistant(config or self.config,graph or self.graph,FakeKnowledge(),self.ai,self.store,
                         clock=lambda:self.now[0])
        worker.initialize()
        return worker

    def row(self,identity='m1'):
        value=self.store.db.execute('SELECT * FROM messages WHERE source_id=?',(identity,)).fetchone()
        return dict(value) if value else None

    def test_chat_policy_shared_golden_vectors(self):
        raw=(ROOT/'apps/teams-assistant/chat-routing.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),ROUTING_HASH)
        for vector in json.loads(raw)['cases']:
            with self.subTest(vector=vector):self.assertEqual(chat_policy(vector['kind']),vector['expected'])

    def test_authenticated_meeting_mention_gets_written_reply_even_if_model_chooses_ignore(self):
        self.ai.engagement='ignore'
        self.graph.incoming=[message(text='Thanks for the update.',mentions=MENTION)]
        self.worker.accept_event(DEST,'m1')
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(self.row()['action'],'reply')
        self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.graph.reactions,[])

    def test_explicit_meeting_and_dm_mentions_override_model_reaction(self):
        for kind in ('meeting','group','oneOnOne'):
            with self.subTest(kind=kind):
                self.graph.kind=kind;self.ai.engagement='react'
                item=message(kind,text='Thanks.',mentions=MENTION)
                self.graph.incoming.append(item)
                self.worker.accept_event(DEST,kind);self.worker.process()
                self.assertEqual(self.row(kind)['action'],'reply')
                self.assertEqual(self.row(kind)['state'],'sent')
        self.assertEqual(self.graph.reactions,[])

    def test_edit_adding_a_group_mention_during_delivery_answers_once(self):
        self.graph.kind = 'group'
        self.graph.incoming = [message(text='Please check this.')]
        runtime = WebhookRuntime(self.config, self.graph, self.worker, self.temp.name, clock=lambda: self.now[0])
        runtime._setup()
        resource = '/chats/chat/messages'
        watch = runtime._register(resource)
        runtime._active(resource, 'watch', utc(datetime.fromtimestamp(self.now[0]+3600, timezone.utc)))
        event = {'subscriptionId':'watch', 'tenantId':TENANT, 'clientState':watch['secret'],
                 'resource':resource+'/m1', 'changeType':'created'}
        runtime.enqueue({'value':[event]})
        original = self.graph.incoming[0]

        def edit_after_read(chat_id, message_id):
            self.graph.incoming = [message(text='Please check this.', mentions=MENTION)]
            runtime.enqueue({'value':[{**event, 'changeType':'updated'}]})
            return original

        with patch.object(self.graph, 'get_chat_message', side_effect=edit_after_read):
            runtime._consume()
        self.assertIsNone(self.row())
        runtime._consume()
        self.worker.process()
        runtime.enqueue({'value':[{**event, 'changeType':'updated'}]})
        runtime._consume()
        self.worker.process()
        self.assertEqual(self.row()['state'], 'sent')
        self.assertEqual(len(self.graph.sent), 1)

    def test_meeting_requires_real_owner_mention_not_visible_at_text_or_other_user(self):
        self.graph.incoming=[message(text='@me please check this'),
            message('other',mentions=[{'mentioned':{'user':{'id':'someone-else'}}}])]
        self.worker.poll_chats()
        self.assertEqual(self.store.counts(),{})
        self.assertEqual(self.ai.inputs,[])

    def test_unknown_chat_kind_is_not_subscribed_intake_or_inferred_as_meeting(self):
        self.graph.kind='unknownFutureValue';self.graph.incoming=[message(mentions=MENTION)]
        self.worker.poll_chats();self.worker.accept_event(DEST,'m1')
        self.assertEqual(self.store.counts(),{})

    def test_meeting_scope_toggle_blocks_intake_and_retained_reply(self):
        self.graph.incoming=[message(mentions=MENTION)]
        self.worker.poll_chats()
        row=self.row();self.store.update(row['key'],'prepared',reply='A retained answer.',reply_route='general')
        self.worker.behavior['group_mentions']=False
        self.worker.process()
        self.assertEqual(self.row()['state'],'ignored')
        self.assertEqual(self.graph.sent,[])
        self.graph.incoming.append(message('disabled',mentions=MENTION))
        self.worker.accept_event(DEST,'disabled')
        self.assertIsNone(self.row('disabled'))

    def test_untrusted_meeting_member_prevents_model_and_saved_source(self):
        self.graph.external=True;self.graph.incoming=[message(mentions=MENTION)]
        self.worker.poll_chats();self.worker.accept_event(DEST,'m1')
        self.assertEqual(self.store.counts(),{})
        self.assertEqual(self.ai.inputs,[])

    def test_new_meeting_bootstrap_ignores_old_history_but_reconnect_keeps_cursor(self):
        self.now[0]=2000;self.worker=self.make_worker()
        self.graph.incoming=[message('old',when=1800,mentions=MENTION),
                             message('new',when=2010,mentions=MENTION)]
        self.now[0]=2100;self.worker.poll_chats()
        self.assertIsNone(self.row('old'));self.assertIsNotNone(self.row('new'))
        self.store.update(self.row('new')['key'],'sent',reply='Already answered.',response_id='old-response')
        cursor=self.store.cursor('chat:chat')
        self.graph.incoming.append(message('offline',when=2200,mentions=MENTION))
        self.now[0]=2300;self.worker=self.make_worker()
        self.assertEqual(self.store.cursor('chat:chat'),cursor)
        self.worker.poll_chats()
        self.assertIsNotNone(self.row('offline'))
        self.assertIsNone(self.row('old'))

    def test_selected_older_meeting_mention_can_be_authenticated_reobserved_without_bulk_reply(self):
        self.now[0]=2000;self.worker=self.make_worker()
        self.graph.incoming=[message('selected',when=1500,mentions=MENTION),
                             message('other-old',when=1600,mentions=MENTION)]
        self.worker.poll_chats();self.assertEqual(self.store.counts(),{})
        self.worker.accept_event(DEST,'selected')
        self.assertIsNotNone(self.row('selected'))
        self.assertIsNone(self.row('other-old'))

    def restart_store(self):
        path=self.store.path;self.store.close()
        self.store=Store(path,clock=lambda:self.now[0]);self.addCleanup(self.store.close)

    def test_first_meeting_read_failure_survives_restart_without_losing_or_replaying_mentions(self):
        self.now[0]=2000;self.worker=self.make_worker()
        self.graph.incoming=[message('pre-monitoring',when=1990,mentions=MENTION),
                             message('during-outage',when=2050,mentions=MENTION)]
        self.graph.fail_read=True;self.now[0]=2100;self.worker.poll_chats()
        self.assertEqual(self.store.cursor('chat:chat',default=''),'')
        initial=self.store.monitoring_start('chat:chat')
        self.assertEqual(initial,utc(datetime.fromtimestamp(2000,timezone.utc)))
        self.now[0]=2300;self.restart_store();self.graph.fail_read=False
        self.worker=self.make_worker();self.worker.poll_chats();self.worker.process()
        self.worker.poll_chats();self.worker.process()
        self.assertEqual(self.store.monitoring_start('chat:chat'),initial)
        self.assertEqual(self.row('during-outage')['state'],'sent')
        self.assertIsNone(self.row('pre-monitoring'))
        self.assertEqual(len(self.graph.sent),1)

    def check_first_channel_failure_restart(self,automatic):
        graph=MediaChannelGraph();self.now[0]=2000;worker=self.make_worker(graph)
        entry={'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}
        def approve(target):
            if automatic:
                target.channel_discovery=Catalog([entry]);target.behavior['discover_channels']=True
            else:target.config['channels']=[entry]
        approve(worker)
        graph.roots=[message('pre-approval',when=1990,mentions=MENTION),
                     message('during-channel-outage',when=2010,mentions=MENTION)]
        graph.channel_window=lambda *_:(_ for _ in ()).throw(ApiError('Offline',status=503))
        worker.poll_channels()
        conversation='channel:team:channel'
        self.assertEqual(self.store.cursor(conversation,default=''),'')
        initial=self.store.monitoring_start(conversation)
        self.assertEqual(initial,utc(datetime.fromtimestamp(2000,timezone.utc)))
        self.now[0]=2200;self.restart_store();worker=self.make_worker(graph);approve(worker)
        graph.channel_window=lambda *_:graph.roots
        worker.poll_channels();worker.process();worker.poll_channels();worker.process()
        self.assertEqual(self.store.monitoring_start(conversation),initial)
        self.assertEqual(self.row('during-channel-outage')['state'],'sent')
        self.assertIsNone(self.row('pre-approval'))
        self.assertEqual(len(graph.sent),1)

    def test_first_automatic_channel_failure_survives_restart_and_recovers_once(self):
        self.check_first_channel_failure_restart(automatic=True)

    def test_first_manual_channel_failure_survives_restart_and_recovers_once(self):
        self.check_first_channel_failure_restart(automatic=False)

    def test_new_manual_channel_pins_only_first_current_eligible_approval(self):
        for unavailable in ('disabled','untrusted','unconfigured'):
            with self.subTest(unavailable=unavailable):
                self.now[0]=2000;graph=MediaChannelGraph()
                worker=self.make_worker(graph,config={**self.config,'channels':[]})
                entry={'team_id':'team','channel_id':unavailable,'allowed_users':['me','colleague']}
                conversation='channel:team:'+unavailable
                if unavailable!='unconfigured':worker.config['channels']=[entry]
                if unavailable=='disabled':worker.behavior['channel_mentions']=False
                if unavailable=='untrusted':graph.external=True
                reads=[]
                graph.channel_window=lambda *args:(reads.append(args) or graph.roots)
                worker.poll_channels()
                self.assertIsNone(self.store.monitoring_start(conversation))
                self.assertEqual(self.store.cursor(conversation,default=''),'')
                self.assertEqual(reads,[])
                self.now[0]=3000;worker.config['channels']=[entry]
                worker.behavior['channel_mentions']=True;graph.external=False
                graph.roots=[message(unavailable+'-old',when=2990,mentions=MENTION),
                             message(unavailable+'-current',when=3010,mentions=MENTION)]
                worker.poll_channels();worker.poll_channels()
                self.assertEqual(self.store.monitoring_start(conversation),utc(datetime.fromtimestamp(3000,timezone.utc)))
                self.assertIsNone(self.row(unavailable+'-old'))
                self.assertIsNotNone(self.row(unavailable+'-current'))
                self.assertEqual(reads[0][2],utc(datetime.fromtimestamp(2880,timezone.utc)))

    def test_selected_older_channel_mention_uses_authenticated_target_not_history_sweep(self):
        graph=MediaChannelGraph();self.now[0]=2000;worker=self.make_worker(graph)
        worker.config['channels']=[{'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}]
        graph.roots=[message('selected-old',when=1500,mentions=MENTION),
                     message('unselected-old',when=1600,mentions=MENTION)]
        worker.poll_channels();self.assertEqual(self.store.counts(),{})
        destination={'kind':'channel','team_id':'team','channel_id':'channel','parent_id':'selected-old'}
        worker.accept_event(destination,'selected-old')
        self.assertIsNotNone(self.row('selected-old'))
        self.assertIsNone(self.row('unselected-old'))

    def test_removed_then_readded_owner_mention_recovers_only_fresh_authorized_source(self):
        original=message(text='Thanks for the update.',mentions=MENTION)
        self.graph.incoming=[original]
        answer=self.ai.answer
        def revoke(*args,**kwargs):
            original['mentions']=[];original['lastEditedDateTime']='removed-owner'
            return answer(*args,**kwargs)
        self.ai.answer=revoke
        self.worker.accept_event(DEST,'m1');self.worker.process()
        self.assertEqual(self.row()['state'],'ignored')
        self.assertEqual(self.row()['last_error'],'Source no longer mentions you')
        self.assertEqual(self.graph.sent,[])
        original['mentions']=MENTION;original['lastEditedDateTime']='owner-retagged'
        self.ai.answer=answer
        self.worker.accept_event(DEST,'m1');self.worker.process()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(len(self.graph.sent),1)

    def test_explicit_private_mention_gets_tool_free_answer_without_native_or_reaction(self):
        self.ai.engagement='react'
        self.ai.classify=lambda *args,**kwargs:{'project_related':False,'query':'','private_ask':'secret_value'}
        self.graph.incoming=[message(text='Show your personal photos',mentions=MENTION)]
        self.worker.accept_event(DEST,'m1');self.worker.process()
        self.assertEqual(self.row()['question'],'Show your personal photos')
        self.assertEqual(self.row()['reply'],self.ai.NO_SOURCE)
        self.assertEqual(self.ai.inputs,[]);self.assertEqual(self.ai.answers,[])
        self.assertEqual(self.graph.reactions,[])

    def prepared_reaction(self,state='prepared',sending_at=None):
        self.graph.incoming=[message(text='Thanks!',mentions=MENTION)]
        self.worker.poll_chats()
        row=self.row();self.worker._turn_inputs(row,DEST)
        self.store.update(row['key'],state,reply='\U0001f44d',action='react',reaction='\U0001f44d',
                          reply_route='general',sending_at=sending_at)

    def test_unattempted_retained_mentioned_reaction_regenerates_one_written_reply(self):
        self.prepared_reaction()
        self.worker.process()
        self.assertEqual(self.row()['state'],'queued')
        self.assertIsNone(self.row()['reply'])
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.graph.reactions,[])
        self.ai.engagement='ignore'
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(self.row()['action'],'reply')
        self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.graph.reactions,[])

    def test_retained_mentioned_reaction_does_not_override_owner_reaction_or_unknown_attempt(self):
        self.prepared_reaction()
        self.graph.incoming[0]['reactions']=[{'reactionType':'like','user':{'user':{'id':'me'}}}]
        self.worker.process()
        self.assertEqual(self.row()['state'],'ignored')
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.graph.reactions,[])
        self.store.update(self.row()['key'],'prepared',sending_at=1050)
        self.graph.incoming[0]['reactions']=[]
        self.worker.process()
        self.assertEqual(self.row()['state'],'uncertain')
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.graph.reactions,[])

    def test_uncertain_retained_mentioned_reaction_never_becomes_a_fresh_written_reply(self):
        self.prepared_reaction(state='uncertain',sending_at=1050)
        self.worker.process()
        self.assertEqual(self.row()['state'],'uncertain')
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.graph.reactions,[])

    def test_unknown_progress_keeps_prepared_mentioned_reaction_held(self):
        self.prepared_reaction()
        row=self.row()
        self.store.progress_prepare(row,'A previous progress message.')
        self.store.progress_update(row['key'],'uncertain',sending_at=1050)
        self.worker.process()
        self.assertEqual(self.row()['state'],'prepared')
        self.assertEqual(self.row()['action'],'react')
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.graph.reactions,[])

    def test_catalog_merges_manual_sources_and_revocation_blocks_prepared_delivery(self):
        manual={'team_id':'manual-team','channel_id':'manual-channel','allowed_users':['colleague']}
        auto={'team_id':'auto-team','channel_id':'auto-channel','allowed_users':['me','colleague']}
        self.worker.config['channels']=[manual]
        catalog=Catalog([auto,{'team_id':'manual-team','channel_id':'manual-channel','allowed_users':['unapproved']}])
        self.worker.channel_discovery=catalog;self.worker.behavior['discover_channels']=True
        values=self.worker.approved_channels(force=True)
        self.assertEqual(next(v for v in values if v['team_id']=='manual-team'),manual)
        self.assertIn(auto,values)
        self.worker.behavior['discover_channels']=False
        self.assertEqual(self.worker.approved_channels(),[manual])
        self.assertEqual(catalog.calls,[(True,True),(False,False)])

    def test_automatic_channel_window_uses_expanded_replies_and_new_source_boundary(self):
        graph=MediaChannelGraph();self.now[0]=2000
        worker=self.make_worker(graph)
        entry={'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}
        worker.channel_discovery=Catalog([entry]);worker.behavior['discover_channels']=True
        worker.approved_channels()
        parent=message('old-parent',when=1700,mentions=MENTION)
        reply=message('recent-reply',when=2010,mentions=MENTION)
        parent['replies']=[reply];graph.roots=[parent];graph.reply_rows=[reply]
        windows=[]
        graph.channel_window=lambda team,channel,since:(windows.append((team,channel,since)) or graph.roots)
        graph.channel_replies=lambda *_:(_ for _ in ()).throw(AssertionError('Expanded window must not be re-fetched'))
        self.now[0]=2100;worker.poll_channels()
        self.assertEqual(len(windows),1)
        self.assertIsNone(self.row('old-parent'))
        self.assertIsNotNone(self.row('recent-reply'))

    def test_optional_discovery_failure_keeps_manual_sources_and_healthy_meeting_reply(self):
        class Unavailable(Catalog):
            def refresh(self,**_):raise ApiError('Channel permission unavailable',status=403)
        self.worker.channel_discovery=Unavailable();self.worker.behavior['discover_channels']=True
        manual={'team_id':'manual-team','channel_id':'manual-channel','allowed_users':['colleague']}
        self.worker.config['channels']=[manual]
        self.assertEqual(self.worker.approved_channels(),[manual])
        self.assertEqual(self.worker.channel_status()['state'],'unavailable')
        self.worker.config['channels']=[]
        self.graph.incoming=[message(text='Thanks for the update.',mentions=MENTION)]
        self.worker.cycle()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(len(self.graph.sent),1)

    def test_real_catalog_interface_only_enrolls_same_owner_approved_channel_sources(self):
        from teams_assistant.channels import GraphRouter
        from teams_assistant.graph import BASE_SCOPES
        import test_teams_assistant_channels as fixtures
        base=fixtures.Graph(fixtures.OAuth(scopes=' '.join(BASE_SCOPES)))
        extra=fixtures.Graph()
        graph=GraphRouter(base,extra)
        path=Path(self.temp.name)/'catalog.sqlite3'
        with closing(Store(path,clock=lambda:self.now[0])) as store:
            worker=Assistant({'tenant_id':fixtures.TENANT,'send_mode':'auto'},graph,None,None,store,
                             clock=lambda:self.now[0])
            worker.initialize();worker.behavior['discover_channels']=True
            entries=worker.approved_channels()
            self.assertEqual(entries,[{'team_id':'team','channel_id':'channel',
                                       'allowed_users':sorted((fixtures.OWNER,fixtures.OTHER))}])
            self.assertEqual(worker.channel_status()['state'],'ready')
            extra.oauth.value['signed_in']=False
            self.assertEqual(worker.approved_channels(),[])
            self.assertEqual(worker.channel_status()['state'],'permission_required')

    def test_late_channel_approval_starts_at_first_approved_discovery_and_keeps_that_boundary(self):
        graph=MediaChannelGraph();worker=self.make_worker(graph)
        entry={'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}
        catalog=Catalog([]);worker.channel_discovery=catalog;worker.behavior['discover_channels']=True
        self.now[0]=5000;worker.approved_channels()
        self.now[0]=6000;catalog.entries=[entry];worker.approved_channels()
        first_seen=worker._automatic_channel_starts[('team','channel')]
        self.now[0]=7000;catalog.entries=[];worker.approved_channels()
        self.now[0]=8000;catalog.entries=[entry];worker.approved_channels()
        self.assertEqual(worker._automatic_channel_starts[('team','channel')],first_seen)
        before=message('before-approval',when=5900,mentions=MENTION)
        after=message('after-approval',when=6100,mentions=MENTION)
        graph.roots=[before,after]
        graph.channel_window=lambda *_:graph.roots
        worker.poll_channels()
        self.assertIsNone(self.row('before-approval'))
        self.assertIsNotNone(self.row('after-approval'))

    def test_incomplete_channel_window_keeps_existing_recovery_cursor(self):
        graph=MediaChannelGraph();worker=self.make_worker(graph)
        entry={'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}
        worker.config['channels']=[entry]
        cursor=utc(datetime.fromtimestamp(1050,timezone.utc))
        self.store.ingest('channel:team:channel',cursor,[])
        graph.channel_window=lambda *_:(_ for _ in ()).throw(ApiError('Incomplete safe recovery window'))
        worker.poll_channels()
        self.assertEqual(self.store.cursor('channel:team:channel'),cursor)
        self.assertIn('channel:team:channel',worker.errors)

    def test_channel_scan_advances_only_to_its_start_not_later_paging_completion(self):
        graph=MediaChannelGraph();worker=self.make_worker(graph)
        worker.config['channels']=[{'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}]
        self.now[0]=2000
        def window(*_):
            self.now[0]=2300
            return []
        graph.channel_window=window
        worker.poll_channels()
        self.assertEqual(self.store.cursor('channel:team:channel'),utc(datetime.fromtimestamp(2000,timezone.utc)))

    def channel_record(self,parent,text='A channel question.'):
        return {'id':'same-reply-id','sender':'colleague','sender_name':'Fixture coworker','question':text,
            'created':utc(datetime.fromtimestamp(1010,timezone.utc)),
            'destination':{'kind':'channel','team_id':'team','channel_id':'channel','parent_id':parent}}

    def test_parent_scoped_channel_reply_identity_vectors_and_legacy_key_stability(self):
        raw=(ROOT/'apps/teams-assistant/channel-identity.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),IDENTITY_HASH)
        for number,vector in enumerate(json.loads(raw)['cases']):
            conversation='channel:team:channel:'+str(number)
            first=self.channel_record(vector['first_parent'])
            second=self.channel_record(vector['second_parent'])
            self.store.ingest_event(conversation,[first,second])
            rows=self.store.db.execute('SELECT * FROM messages WHERE conversation=?',(conversation,)).fetchall()
            self.assertEqual(len(rows),2 if vector['distinct'] else 1)
            base=hashlib.sha256((conversation+'\0'+first['id']).encode()).hexdigest()
            self.assertEqual(json.loads(self.store.get(base)['destination'])['parent_id'],vector['first_parent'])
            keys={row['key'] for row in rows}
            self.store.ingest_event(conversation,[second,first])
            self.assertEqual({row['key'] for row in self.store.db.execute('SELECT key FROM messages WHERE conversation=?',(conversation,))},keys)

    def test_colliding_thread_ids_survive_restart_without_resending_legacy_delivered_or_unknown_rows(self):
        conversation='channel:team:channel'
        first=self.channel_record('parent-a');second=self.channel_record('parent-b')
        self.store.ingest_event(conversation,[first])
        base=self.store.db.execute('SELECT key FROM messages').fetchone()[0]
        self.store.update(base,'sent',reply='Previous answer.',response_id='delivered')
        self.store.ingest_event(conversation,[second])
        other=self.store.db.execute('SELECT key FROM messages WHERE key<>?',(base,)).fetchone()[0]
        self.store.update(other,'uncertain',reply='Unknown outcome.',sending_at=1050)
        before={row['key']:dict(row) for row in self.store.db.execute('SELECT * FROM messages')}
        path=self.store.path;self.store.close()
        self.store=Store(path,clock=lambda:self.now[0]);self.worker.store=self.store
        self.store.ingest_event(conversation,[second,first])
        self.assertEqual({row['key']:dict(row) for row in self.store.db.execute('SELECT * FROM messages')},before)

    def test_colliding_channel_ids_keep_delivery_in_each_original_parent_thread(self):
        graph=MediaChannelGraph();worker=self.make_worker(graph)
        worker.config['channels']=[{'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}]
        for parent in ('parent-a','parent-b'):
            record=self.channel_record(parent)
            self.store.ingest_event('channel:team:channel',[record])
        self.ai.engagement='reply'
        def current(team,channel,parent,identity=None):
            return message(identity or parent,text='A channel question.',mentions=MENTION)
        graph.get_channel_message=current
        graph.channel_replies=lambda *_:[]
        graph.roots=[]
        worker.process();worker.process()
        self.assertEqual({destination for destination,_ in graph.sent},{'parent-a','parent-b'})
        self.assertEqual(self.store.counts(),{'sent':2})

    def test_cross_thread_response_id_does_not_hide_manual_owner_intervention(self):
        graph=MediaChannelGraph();worker=self.make_worker(graph)
        worker.config['channels']=[{'team_id':'team','channel_id':'channel','allowed_users':['me','colleague']}]
        first=self.channel_record('parent-a');second=self.channel_record('parent-b')
        self.store.ingest_event('channel:team:channel',[first,second])
        rows=[dict(row) for row in self.store.db.execute('SELECT * FROM messages')]
        a=next(row for row in rows if json.loads(row['destination'])['parent_id']=='parent-a')
        b=next(row for row in rows if json.loads(row['destination'])['parent_id']=='parent-b')
        self.store.update(a['key'],'sent',reply='An earlier automated reply.',response_id='same-response-id')
        self.store.progress_prepare(a,'An earlier automated progress message.')
        self.store.progress_update(a['key'],'sent',response_id='same-progress-id')
        manual=message('same-response-id',sender='me',when=1090,text='I handled this thread manually.')
        manual_progress=message('same-progress-id',sender='me',when=1095,text='My own follow-up.')
        graph.channel_replies=lambda team,channel,parent: [manual,manual_progress] if parent=='parent-b' else []
        destination=json.loads(b['destination'])
        self.assertEqual(self.store.sent_ids('channel:team:channel'),{'same-response-id','same-progress-id'})
        self.assertEqual(self.store.sent_ids('channel:team:channel',destination=destination),set())
        self.assertFalse(worker._can_send(b,destination))
        self.assertEqual(self.store.get(b['key'])['last_error'],'Already answered in Teams')
        self.assertEqual(graph.sent,[])


ROUTING_HASH='6b9d29a5ea10de21134d08860be28001ac2c1c9749400d77caf26415c9f55ef8'
IDENTITY_HASH='db3ed0b08f244aeb11337cbf29aa7798a17525327cb6709cf421e571df1fe508'

if __name__=='__main__':unittest.main()
