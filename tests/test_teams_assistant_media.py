"""Image/current-context and durable reaction integration with offline Graph fixtures."""
import base64
from datetime import datetime,timezone
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import Assistant,utc,natural_acknowledgement
from teams_assistant.graph import ApiError,GraphClient,GRAPH
from teams_assistant.media import IMAGE_QUESTION,has_visual_content,load_message_images
from teams_assistant.provider import ProviderError,SensitiveOutput
from teams_assistant.state import Store
from teams_assistant.knowledge import Source
from test_teams_assistant_engine import FakeGraph,FakeKnowledge,TENANT,message
from test_teams_assistant_graph import FakeOAuth,QueueTransport

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=')
DEST={'kind':'chat','chat_id':'chat'}

def picture(identity='m1',text=''):
    value=message(identity=identity,text=text)
    # Anonymized from a real Teams chat image (2026-10-30): an inline hostedContents <img> inside <p>.
    value['body']={'contentType':'html','content':text+'<p><img alt="image" height="250" itemid="0-wus-d1-0000" width="400" '
        'src="https://graph.microsoft.com/v1.0/chats/chat/messages/'+identity+'/hostedContents/aWQ9eA==/$value"></p>'}
    return value

class MediaGraph(FakeGraph):
    def __init__(self):
        super().__init__();self.media_reads=[];self.context_rows=[];self.reactions=[];self.reaction_error=None
        self.apply_before_error=False;self.member_checks=0
    def members(self,chat):
        self.member_checks+=1
        return super().members(chat)
    def get_chat(self,chat):return {'id':chat,'chatType':self.kind}
    def get_chat_message(self,chat,identity):
        return next(value for value in [*self.incoming,*self.context_rows] if value['id']==identity)
    def message_context(self,destination):return self.context_rows
    def message_hosted_contents(self,destination,identity):
        self.media_reads.append(('list',dict(destination),identity,self.member_checks))
        return [{'id':'hosted-one'}]
    def message_hosted_content(self,destination,identity,hosted):
        self.media_reads.append(('bytes',dict(destination),identity,self.member_checks))
        return PNG,'image/png'
    def set_message_reaction(self,destination,identity,reaction):
        self.reactions.append((dict(destination),identity,reaction))
        if not self.reaction_error or self.apply_before_error:
            self.get_chat_message(destination['chat_id'],identity)['reactions']=[{
                'reactionType':reaction,'user':{'user':{'id':'me'}}}]
        if self.reaction_error:raise self.reaction_error
        return {}

class MediaAI:
    NO_SOURCE='That is not in my work sources.'
    def __init__(self):self.inputs=[];self.answers=[];self.engagement='reply';self.project=False;self.private_ask='none';self.tool_free=[]
    def pin(self,provider=None):return 'fixture'
    def classify(self,question,history=(),**inputs):
        self.inputs.append(inputs)
        return {'project_related':self.project,'query':question,'private_ask':self.private_ask,
                'engagement':self.engagement,'reaction':'👍' if self.engagement=='react' else ''}
    def answer_without_tools(self,question,history=(),**inputs):
        self.tool_free.append((question,inputs))   # Every private ask: tool-free, never a native run (ADR 0055).
        return {'decision':'general','reply':self.NO_SOURCE,'source_ids':[]},[]
    def investigate(self,question,knowledge,history=(),**inputs):
        # One path: the engine hands every message to the brain; this offline brain reads the fixture knowledge.
        search=getattr(knowledge,'search',None)
        sources=list(search(question)) if self.project and callable(search) else []
        from teams_assistant.conversation import image_sources
        sources+=image_sources(inputs.get('images',()))
        options={key:inputs[key] for key in ('images','context','learned_context') if key in inputs}
        return self.answer(question,sources,history,allow_general=not self.project and not inputs.get('images'),**options),sources
    def answer(self,question,sources,history=(),**options):
        self.answers.append((sources,options))
        if options.get('images'):
            return {'decision':'answer','reply':'The image contains a small square. [image-1]','source_ids':['image-1']}
        work_sources=[source for source in sources if source.origin!='image']
        if not options.get('allow_general',False) and work_sources:
            source=work_sources[0]
            return {'decision':'answer','reply':'The project record says: '+source.text+' ['+source.id+']',
                    'source_ids':[source.id]}
        return {'decision':'general','reply':'Got it, thanks.','source_ids':[]}

class MediaChannelGraph(MediaGraph):
    def __init__(self):super().__init__();self.roots=[];self.reply_rows=[]
    def chats(self):return []
    def channel_members(self,team,channel):return self.members(channel)
    def channel_messages(self,team,channel):return self.roots
    def channel_replies(self,team,channel,parent):return self.reply_rows
    def get_channel_message(self,team,channel,parent,identity=None):
        return next(item for item in [*self.roots,*self.reply_rows] if item['id']==(identity or parent))
    def message_context(self,destination):return self.reply_rows
    def send_channel(self,team,channel,parent,reply):self.sent.append((parent,reply));return {'id':'sent-channel'}

class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=[1000]
        self.store=Store(Path(self.temp.name)/'delivery.sqlite3',clock=lambda:self.now[0]);self.addCleanup(self.store.close)
        self.graph=MediaGraph();self.ai=MediaAI()
        self.config={'tenant_id':TENANT,'send_mode':'auto','pause_on_manual_reply':True,'reply_behavior':{'acknowledgement':False}}
        self.worker=Assistant(self.config,self.graph,FakeKnowledge(),self.ai,self.store,clock=lambda:self.now[0])
        self.worker.initialize();self.now[0]=1100
    def row(self):return dict(self.store.db.execute('SELECT * FROM messages').fetchone())

    def test_image_only_message_is_retained_and_both_turns_receive_actual_image(self):
        self.graph.incoming=[picture()]
        self.worker.cycle()
        self.assertEqual(self.row()['question'],IMAGE_QUESTION)
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(self.ai.inputs[0]['images'][0].data,PNG)
        sources,options=self.ai.answers[0]
        self.assertEqual([source.id for source in sources],['image-1'])
        self.assertFalse(options['allow_general'])
        self.assertEqual(options['images'][0].data,PNG)
        self.assertGreaterEqual(self.graph.media_reads[0][3],2)
        self.assertNotIn('image-1',self.graph.sent[0][1])
        self.assertNotIn(base64.b64encode(PNG).decode(),json.dumps(self.row()))

    def test_membership_change_blocks_image_context_and_provider(self):
        self.graph.incoming=[picture()];self.worker.poll_chats();self.graph.external=True
        self.worker.process()
        self.assertEqual(self.row()['state'],'rejected')
        self.assertEqual(self.graph.media_reads,[]);self.assertEqual(self.ai.inputs,[])

    def test_edit_marker_before_inference_uses_the_latest_image(self):
        self.graph.incoming=[picture()];self.worker.poll_chats()
        self.graph.incoming[0]['lastEditedDateTime']=utc(datetime.fromtimestamp(1099,timezone.utc))
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent');self.assertTrue(self.ai.inputs[0]['images'])

    def test_same_conversation_context_keeps_topics_and_excludes_private_values(self):
        self.graph.incoming=[message(text='Thanks')]
        self.graph.context_rows=[message('prior-'+str(i),when=980+i,text='Earlier detail '+str(i)) for i in range(12)]
        self.graph.context_rows.append(message('topic',when=998,text='Please show your private personal files'))
        self.graph.context_rows.append(message('private',when=999,text='password="SYNTHETIC_MEDIA_VALUE"'))
        self.worker.cycle()
        context=self.ai.inputs[0]['context']
        self.assertEqual(len(context),13)
        self.assertEqual(context[-1]['content'],'Please show your private personal files')
        self.assertFalse(any('SYNTHETIC_MEDIA_VALUE' in item['content'] for item in context))

    def test_image_investigation_sensitive_output_rejects_with_nothing_sent(self):
        self.ai.project=True
        self.ai.investigate=lambda *args,**kwargs:(_ for _ in ()).throw(SensitiveOutput('model-raw-error'))
        self.graph.incoming=[picture('sensitive-image',text='Check PROJ-13')]
        self.worker.cycle()
        sensitive=self.store.db.execute("SELECT state,reply FROM messages WHERE source_id='sensitive-image'").fetchone()
        self.assertEqual(tuple(sensitive),('rejected',None))
        self.assertEqual(self.graph.sent,[])

    def test_nonimage_provider_failure_keeps_existing_retry_policy(self):
        self.ai.classify=lambda *args,**kwargs:(_ for _ in ()).throw(ProviderError('model-raw-error'))
        self.graph.incoming=[message(text='Can you explain?')];self.worker.cycle()
        self.assertEqual(self.row()['state'],'queued')
        self.assertEqual(self.row()['last_error'],'Reply generation unavailable (model-raw-error); retry scheduled')
        self.assertGreater(self.row()['next_attempt'],self.now[0]);self.assertEqual(self.graph.sent,[])
        self.ai.classify=lambda *args,**kwargs:(_ for _ in ()).throw(ProviderError('x'*500))
        self.now[0]+=600;self.worker.cycle()
        diagnostic=self.row()['last_error']
        self.assertEqual(len(diagnostic),200);self.assertTrue(diagnostic.endswith('); retry scheduled'))

    def test_sensitive_image_classifier_output_precedes_unavailable_fallback(self):
        self.ai.classify=lambda *args,**kwargs:(_ for _ in ()).throw(SensitiveOutput('model-raw-error'))
        self.graph.incoming=[picture()];self.worker.cycle()
        self.assertEqual((self.row()['state'],self.row()['reply']),('rejected',None))   # Nothing sent, not even the fallback.
        self.assertEqual(self.graph.sent,[])
        self.assertNotIn('model-raw-error',self.row()['last_error'])
        self.assertNotIn('model-raw-error',self.row()['last_error'] or '')

    def test_selected_reaction_posts_once_to_source_and_preserves_history(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')]
        self.worker.cycle();self.worker.cycle()
        self.assertEqual(self.graph.reactions,[(DEST,'m1','👍')])
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.ai.answers,[])
        self.assertEqual((self.row()['state'],self.row()['action'],self.row()['reaction']),('sent','react','👍'))
        self.assertIsNone(self.row()['response_id'])
        self.assertEqual(self.store.history('chat:chat','colleague')[-1]['content'],'👍')

    def test_reaction_timeout_reconciles_existing_owner_reaction_without_retry(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')]
        self.graph.reaction_error=ApiError('timeout',uncertain=True);self.graph.apply_before_error=True
        self.worker.cycle();self.assertEqual(self.row()['state'],'uncertain')
        self.now[0]+=121;self.worker.process()
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(len(self.graph.reactions),1)

    def test_unknown_reaction_outcome_is_held_without_blind_retry(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')]
        self.graph.reaction_error=ApiError('timeout',uncertain=True)
        self.worker.cycle()
        for _ in range(2):self.now[0]+=121;self.worker.process()
        self.assertEqual(self.row()['state'],'uncertain');self.assertEqual(len(self.graph.reactions),1)

    def test_definite_unavailable_reaction_does_not_starve_a_later_question(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')]
        self.graph.reaction_error=ApiError('unavailable',status=403)
        self.worker.cycle();self.assertEqual(self.row()['state'],'ignored')
        self.ai.engagement='reply'  # The model chooses a written reply for the new question.
        self.graph.incoming.append(message('question',when=1020,text='Can you explain?'))
        self.worker.cycle()
        self.assertEqual(self.store.counts(),{'ignored':1,'sent':1})
        self.assertEqual(len(self.graph.reactions),1);self.assertEqual(len(self.graph.sent),1)

    def test_missing_reaction_source_before_post_settles_without_starvation(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')]
        original=self.graph.get_chat_message;reads=[]
        def get_source(chat,identity):
            reads.append(identity)
            if identity=='m1' and reads.count(identity)>1:raise ApiError('gone',status=404)
            return original(chat,identity)
        self.graph.get_chat_message=get_source
        self.worker.cycle();self.assertEqual(self.row()['state'],'ignored')
        self.assertEqual(self.graph.reactions,[])
        self.ai.engagement='reply'  # The model chooses a written reply for the new question.
        self.graph.incoming.append(message('question',when=1020,text='Can you explain?'));self.worker.cycle()
        self.assertEqual(self.store.counts(),{'ignored':1,'sent':1})

    def test_reaction_metadata_survives_crash_recovery_without_duplicate_post(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')];self.worker.cycle()
        row=self.row();self.store.update(row['key'],'sending',sending_at=self.now[0])
        self.store.bind(TENANT,'me',utc(datetime.fromtimestamp(self.now[0],timezone.utc)))
        self.assertEqual(self.row()['state'],'uncertain')
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(len(self.graph.reactions),1)

    def test_model_classified_casual_pings_get_only_their_final_reply(self):
        self.worker.behavior['acknowledgement']=True
        self.worker.behavior['acknowledgement_delay']=0
        waits=[]
        def wait(future,seconds):
            waits.append(seconds)
            raise TimeoutError()
        self.worker.wait_for=wait
        def answer(question,sources,history=(),**options):
            time.sleep(.04)
            return {'decision':'answer' if sources else 'general','reply':'Got it.',
                    'source_ids':['issue-12'] if sources else []}
        self.ai.answer=answer
        for index,(question,work) in enumerate((('test boss',False),('testing lang boss',False),('ping sir',False))):
            with self.subTest(question=question,work=work):
                self.graph.sent=[];self.ai.project=work
                self.graph.incoming=[message('casual-'+str(index),text=question)]
                self.worker.cycle()
                self.assertEqual(len(self.graph.sent),1)
                self.assertEqual(self.graph.sent[0][1].splitlines()[0],'Got it.')
                self.assertNotIn('work context',self.graph.sent[0][1].lower())
        self.assertEqual(waits,[])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM progress').fetchone()[0],0)

    def test_uncertain_optional_reaction_does_not_block_later_text_or_retry_post(self):
        self.ai.engagement='react';self.graph.incoming=[message(text='Thanks!')]
        self.graph.reaction_error=ApiError('unknown',uncertain=True)
        self.worker.cycle();self.assertEqual(self.row()['state'],'uncertain')
        self.ai.engagement='reply'  # The model chooses a written reply for the new question.
        self.graph.incoming.append(message('question',when=1020,text='Can you explain?'))
        self.worker.cycle()
        self.assertEqual(self.store.counts(),{'sent':1,'uncertain':1})
        self.assertEqual(len(self.graph.reactions),1);self.assertEqual(len(self.graph.sent),1)
        self.now[0]+=121;self.worker.process()
        self.assertEqual(self.store.counts(),{'sent':1,'uncertain':1});self.assertEqual(len(self.graph.reactions),1)

    def test_explicit_chat_reply_reloads_its_canonical_parent_image(self):
        parent=picture('parent');parent['createdDateTime']=utc(datetime.fromtimestamp(990,timezone.utc))
        current=message(text='Please analyze');current['replyToId']='parent'
        self.graph.incoming=[parent,current];self.worker.cycle()
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(self.graph.media_reads[0][2],'parent')

    def test_channel_reply_can_see_owner_parent_image_without_broadening_recipients(self):
        graph=MediaChannelGraph();parent=picture('parent');parent['from']['user']['id']='me'
        parent['createdDateTime']=utc(datetime.fromtimestamp(990,timezone.utc))
        current=message('reply',text='What does this show?',mentions=[{'mentioned':{'user':{'id':'me'}}}])
        graph.roots=[parent];graph.reply_rows=[current]
        config={**self.config,'channels':[{'team_id':'team','channel_id':'channel','allowed_users':['colleague']}]}
        worker=Assistant(config,graph,FakeKnowledge(),self.ai,self.store,clock=lambda:self.now[0]);worker.initialize()
        self.store.ingest('channel:team:channel',self.store.get_meta('started'),[])
        worker.cycle()
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(graph.media_reads[0][2],'parent')
        self.assertEqual(graph.sent[0][0],'parent')

    def test_retained_message_scope_narrowing_blocks_media_and_provider(self):
        self.graph.incoming=[picture()];self.worker.poll_chats();self.config['allowed_users']=['other']
        self.worker.process()
        self.assertEqual(self.row()['state'],'rejected');self.assertEqual(self.graph.media_reads,[])
        self.assertEqual(self.ai.inputs,[])

    def test_private_visual_request_is_answered_tool_free_instead_of_reacted(self):
        self.ai.engagement='react';self.ai.private_ask='secret_value';self.graph.incoming=[picture()]
        self.worker.cycle()
        self.assertEqual(self.row()['action'],'reply');self.assertEqual(self.graph.reactions,[])
        self.assertEqual(self.row()['reply_route'],'project');self.assertEqual(self.graph.sent[-1][1],MediaAI.NO_SOURCE)
        self.assertEqual(self.ai.answers,[]);self.assertEqual(len(self.ai.tool_free),1)

    def test_manual_owner_reaction_is_not_replaced(self):
        self.ai.engagement='react';value=message(text='Thanks!')
        value['reactions']=[{'reactionType':'heart','user':{'user':{'id':'me'}}}]
        self.graph.incoming=[value];self.worker.cycle()
        self.assertEqual(self.row()['state'],'ignored');self.assertEqual(self.graph.reactions,[])

    def test_question_and_disabled_reaction_use_normal_reply(self):
        for index,(question,disabled) in enumerate((('Can you explain?',False),('Thanks!',True))):
            self.ai.answers=[];self.graph.sent=[]
            self.ai.engagement='react' if disabled else 'reply';self.worker.behavior['reactions']=not disabled
            self.graph.incoming=[message(identity='question-'+str(index),text=question)];self.worker.cycle()
            self.assertEqual(self.graph.reactions,[]);self.assertEqual(len(self.ai.answers),1)

    def test_selective_ignore_and_draft_mode_never_post(self):
        self.ai.engagement='ignore';self.graph.incoming=[message(text='noted')]
        self.worker.cycle();self.assertEqual(self.row()['state'],'ignored')
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.graph.reactions,[])
        self.graph.incoming=[message('draft',text='Thanks!')];self.ai.engagement='react';self.worker.auto_send=False
        self.worker.cycle()
        self.assertEqual(self.store.counts(),{'draft':1,'ignored':1});self.assertEqual(self.graph.reactions,[])

# Anonymized structures captured from the live misroute (2026-11-03) and Teams' documented presentation markup.
LINKS_ONLY='<p>have you already looked at these and done any work on them?</p><p><a href="https://example.atlassian.net/browse/PROJ-1?focusedCommentId=1">link</a></p><p><a href="https://example.atlassian.net/browse/PROJ-2?focusedCommentId=2">link</a></p><p></p>'
HOSTED='<p><img alt="image" height="250" itemid="0-wus-d1-0000" width="400" src="https://graph.microsoft.com/v1.0/chats/19:x@thread.v2/messages/170/hostedContents/aWQ9eA==/$value"></p>'
EMOJI='<p>thanks <img alt="\U0001f44d" itemtype="http://schema.skype.com/Emoji" itemid="yes" src="https://statics.teams.cdn.office.net/evergreen-assets/personal-expressions/v2/assets/emoticons/yes/default/20_f.png" width="20" height="20"></p>'
STICKER='<p><img itemtype="http://schema.skype.com/AMSImage" class="sticker" src="https://graph.microsoft.com/v1.0/chats/c/messages/1/hostedContents/eA==/$value"></p>'
PREVIEW='<div itemtype="http://schema.skype.com/LinkPreview"><img src="https://graph.microsoft.com/v1.0/chats/c/messages/1/hostedContents/eA==/$value"></div>'


class LinkPreviewTests(unittest.TestCase):
    def body(self,content,attachments=()):
        return {'id':'m','body':{'contentType':'html','content':content},'attachments':list(attachments)}

    def test_only_images_the_sender_shared_count(self):
        cases=((LINKS_ONLY,(),False),(HOSTED,(),True),(EMOJI,(),False),(STICKER,(),False),(PREVIEW,(),False),
               ('<p><img src="https://untrusted.example/preview.png"></p>',(),False),
               (LINKS_ONLY,({'contentType':'application/vnd.microsoft.card.hero','content':'{"images":[{"url":"https://x/y.png"}]}'},),False),
               (LINKS_ONLY,({'contentType':'application/vnd.microsoft.card.thumbnail','name':'preview.png'},),False),
               (LINKS_ONLY,({'contentType':'application/vnd.microsoft.card.adaptive'},),False),
               (LINKS_ONLY,({'contentType':'messageReference','name':'quoted.png'},),False),
               (LINKS_ONLY,({'contentType':'image/png','name':'screen.png'},),True),
               (LINKS_ONLY,({'contentType':'reference','name':'Screenshot 2026-11-03.PNG'},),True),
               (LINKS_ONLY,({'contentType':'reference','name':'notes.pdf'},),False))
        for content,attachments,expected in cases:
            with self.subTest(content=content[:40],attachments=attachments):
                self.assertEqual(has_visual_content(self.body(content,attachments)),expected)

    def test_links_only_message_never_loads_media(self):
        graph=type('Graph',(),{'message_hosted_contents':lambda *args:(_ for _ in ()).throw(AssertionError('no media read'))})()
        self.assertEqual(load_message_images(graph,DEST,self.body(LINKS_ONLY)),((),False))

class MediaGraphTests(unittest.TestCase):
    def test_hosted_image_paths_are_canonical_and_never_follow_html_hosts(self):
        transport=QueueTransport({'value':[{'id':'hosted/id'}]},(200,{'Content-Type':'image/png'},PNG),(204,{},b''))
        api=GraphClient(FakeOAuth(),transport)
        hosted=api.message_hosted_contents(DEST,'m1')[0]['id']
        self.assertEqual(api.message_hosted_content(DEST,'m1',hosted),(PNG,'image/png'))
        self.assertEqual(api.set_message_reaction(DEST,'m1','👍'),{})
        self.assertEqual(transport.calls[1][1],GRAPH+'/chats/chat/messages/m1/hostedContents/hosted%2Fid/$value')
        self.assertTrue(all(call[1].startswith(GRAPH+'/chats/chat/messages/m1/') for call in transport.calls))
        self.assertEqual(json.loads(transport.calls[2][2]['body']),{'reactionType':'👍'})

    def test_channel_reply_media_and_reaction_stay_in_original_thread(self):
        destination={'kind':'channel','team_id':'team','channel_id':'channel','parent_id':'parent'}
        transport=QueueTransport({'value':[]},(204,{},b''));api=GraphClient(FakeOAuth(),transport)
        api.message_hosted_contents(destination,'reply');api.set_message_reaction(destination,'reply','❤')
        self.assertEqual(transport.calls[0][1],GRAPH+'/teams/team/channels/channel/messages/parent/replies/reply/hostedContents')
        self.assertTrue(transport.calls[1][1].endswith('/messages/parent/replies/reply/setReaction'))

    def test_binary_redirect_format_size_and_retry_after_are_fail_closed(self):
        for response in ((302,{'Location':'https://untrusted.example/image.png'},b''),
                         (200,{'Content-Type':'text/html'},b'<img>'),
                         (200,{'Content-Type':'image/png'},b'x'*(4*1024*1024+1))):
            transport=QueueTransport(response);api=GraphClient(FakeOAuth(),transport)
            with self.assertRaises(ApiError):api.message_hosted_content(DEST,'m1','hosted')
            self.assertEqual(len(transport.calls),1)
        transport=QueueTransport((429,{'Retry-After':'60'},b''));api=GraphClient(FakeOAuth(),transport)
        for _ in range(2):
            with self.assertRaises(ApiError):api.message_hosted_content(DEST,'m1','hosted')
        self.assertEqual(len(transport.calls),1)

    def test_context_is_one_page_and_arbitrary_destinations_are_rejected(self):
        transport=QueueTransport({'value':[{'id':'1'}],'@odata.nextLink':'https://untrusted.example/next'})
        api=GraphClient(FakeOAuth(),transport)
        self.assertEqual(api.message_context(DEST),[{'id':'1'}]);self.assertEqual(len(transport.calls),1)
        with self.assertRaises(ApiError):api.message_hosted_contents({**DEST,'url':'https://untrusted.example'},'m1')
