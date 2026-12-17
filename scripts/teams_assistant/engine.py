"""Conversational replies with protected data, fixed recipients and durable recovery.

The Assistant composes the reply: intake (intake.py) decides what is queued, this module turns a queued row into a
reply on an answer lane (lanes.py), and delivery (delivery.py) runs the last checks and sends it. The old intake/delivery method names stay
here as delegates because callers and tests use or replace them on the Assistant.
"""
from datetime import datetime, timedelta, timezone
from collections import OrderedDict
import json
import time

from .graph import ApiError
from .membership import MembershipPolicy
from .privacy import WITHHELD, blocks_request, contains_sensitive_material, PrivacyRegistryUnavailable
from .provider import NativeWithheld, SensitiveOutput, ReplyPrivacyUnavailable
from .behavior import reply_behavior
from .provider import ProviderError, ProviderUnavailable, LocalAI
from .answer_result import note_of, with_failure_code, without_failure_code
from .lanes import Lanes, Pending
from .behavior_settings import behavior_revision
from .formatting import canonical_reply, display_name, text_body, timestamp, utc
from .conversation import engagement_action
from .native_agent import MAX_CONTEXT_MESSAGES, retained_from_older_build
from .media import IMAGE_QUESTION, has_visual_content, load_message_images
from .attachments import read_attached
from .chat_policy import chat_policy
from .state import STALE_REPLY_CONTEXT, StateError
from . import answer_age
from .resource_limits import DIAGNOSTIC_ENTRIES
from .intake import Intake, mentioned, source_revision
from .delivery import Delivery, natural_acknowledgement, source_content_matches   # noqa: F401 (imported from engine)
from . import owner_inbox, engine_rows, voice_intake, owner_send as owner_sends

NATIVE_RETAINED_RERUN='Re-running fresh (the retained local-agent result failed its reply check; no action had been taken)'
NATIVE_RETAINED_REJECTED='Held for owner review (the retained local-agent result failed its reply check; it is not re-run or sent)'
# The same deterministic generation failure this many times in a row stops re-queueing (owner, 2026-11-03).
REPEATED_FAILURE_LIMIT=4
GENERATION_LEAD='Reply generation unavailable'


def generation_failure(error,previous):
    """(state, last_error) after a failed generation: retry, or hold once the same failure repeats.

    Provider availability (credits, limits, login) keeps retrying with backoff. Any other identical
    ProviderError N times in a row is held as Not sent with its fixed reason, never re-run forever.
    """
    tail=lambda count:'; retry scheduled' + (f', same failure {count} of {REPEATED_FAILURE_LIMIT}' if count > 1 else '')
    previous=without_failure_code(previous)   # The code may vary run to run; "same failure" is the fixed reason.
    if not isinstance(error,ProviderError) or isinstance(error,ProviderUnavailable):
        return 'queued',with_failure_code(provider_diagnostic(error,GENERATION_LEAD,'; retry scheduled'),error)
    count=1+next((count for count in range(1,REPEATED_FAILURE_LIMIT) if previous==provider_diagnostic(error,GENERATION_LEAD,tail(count))),0)
    if count>=REPEATED_FAILURE_LIMIT:
        return 'rejected',with_failure_code(provider_diagnostic(error,'Not retried after the same failure repeated',
                                              f'; held after {REPEATED_FAILURE_LIMIT} identical attempts'),error)
    return 'queued',with_failure_code(provider_diagnostic(error,GENERATION_LEAD,tail(count)),error)


def progress_eligible(question,verdict,auto=True):
    """A progress note only for work the classifier found (never banter, private asks or credential requests)."""
    return bool(auto and verdict.get('project_related') is True and not blocks_request(question)
                and verdict.get('private_ask','none')=='none' and verdict.get('banter') is not True)


def provider_diagnostic(error,lead,tail=''):
    """ProviderError text is fixed and non-secret by design; any other failure stays generic."""
    if not isinstance(error,ProviderError) or isinstance(error,SensitiveOutput):return lead+tail
    return f'{lead} ({str(error)[:max(0,197-len(lead)-len(tail))]}){tail}'


class Assistant:
    def __init__(self,config,graph,knowledge,ai,store,clock=time.time,wait_for=None):
        self.config=config;self.graph=graph;self.knowledge=knowledge;self.ai=ai;self.store=store;self.clock=clock
        self.user=None;self.errors=OrderedDict()
        self.auto_send=config.get('send_mode','auto')=='auto'
        self.membership=MembershipPolicy(config)
        self.wait_for=wait_for or (lambda future,seconds:future.result(timeout=seconds))
        self.behavior=reply_behavior(config)
        self.account_name=self.behavior['display_name']
        self.authenticated_name=''
        self.applied_behavior_revision=behavior_revision(config)
        self.before_message=self.after_message=self.learning=self.on_lane=None   # Live worker hooks; learning: lesson_learner
        self.session_started=utc(datetime.fromtimestamp(self.clock(),timezone.utc))
        self.intake=Intake(self)
        self.delivery=Delivery(self)
        self.lanes=Lanes(self)

    # Intake state and steps (intake.py). These names are used and replaced by callers and tests.
    member_cache=property(lambda self:self.intake.member_cache)
    _automatic_channel_starts=property(lambda self:self.intake._automatic_channel_starts)

    @property
    def channel_discovery(self):return self.intake.channel_discovery

    @channel_discovery.setter
    def channel_discovery(self,value):self.intake.channel_discovery=value

    def approved_channels(self,force=False):return self.intake.approved_channels(force=force)
    def channel_status(self):return self.intake.channel_status()
    def poll_chats(self):return self.intake.poll_chats()
    def resync_chat(self,chat_id):return self.intake.resync_chat(chat_id)
    def poll_channels(self):return self.intake.poll_channels()
    def resync_channel(self,team_id,channel_id):return self.intake.resync_channel(team_id,channel_id)
    def accept_event(self,destination,message_id):return self.intake.accept_event(destination,message_id)
    def _scan_chats(self,chats):return self.intake.scan_chats(chats)
    def _trusted_members(self,chat_id,refresh=False):return self.intake.trusted_members(chat_id,refresh=refresh)
    def _trusted_channel_members(self,team_id,channel_id):return self.intake.trusted_channel_members(team_id,channel_id)
    def _current_members(self,destination):return self.intake.current_members(destination)
    def _addressing(self,message,destination,require_mention,allowed):return self.intake.addressing(message,destination,require_mention,allowed)
    def _recent(self,destination,since=None):return self.intake.recent(destination,since=since)
    def _message(self,destination,message_id):return self.intake.message(destination,message_id)

    # Delivery steps (delivery.py). Delivery calls _can_send, _send_reaction and _fresh_source through these names.
    def reconcile(self,row,destination):return self.delivery.reconcile(row,destination)
    def _fresh_source(self,row,destination,**observed):return self.delivery.fresh_source(row,destination,**observed)
    def _can_send(self,row,destination):return self.delivery.can_send(row,destination)
    def _send_progress(self,row,destination,ready,suggestion=None):return self.delivery.send_progress(row,destination,ready,suggestion)
    def _send(self,row,destination):return self.delivery.send(row,destination)
    def _send_reaction(self,row,destination):return self.delivery.send_reaction(row,destination)

    def apply_reply_behavior(self,preferences,revision):
        candidate={**self.config,'reply_behavior':reply_behavior({'reply_behavior':preferences})}
        canonical=behavior_revision(candidate)
        if revision!=canonical:raise ValueError('Invalid reply preference revision')
        candidate['reply_behavior_revision']=canonical
        preferences=candidate['reply_behavior']
        voice={**preferences,'display_name':preferences['display_name'] or self.authenticated_name}
        ai_config=getattr(self.ai,'config',None)
        if isinstance(ai_config,dict):
            self.ai.config={**ai_config,'reply_behavior':voice,'reply_behavior_revision':canonical}
        activity=getattr(self.knowledge,'activity',None)
        if activity is not None and isinstance(getattr(activity,'config',None),dict):
            activity.config={**activity.config,'reply_behavior':preferences,'reply_behavior_revision':canonical}
        self.config=candidate
        self.behavior=preferences
        self.account_name=voice['display_name']
        self.applied_behavior_revision=canonical

    def initialize(self):
        me=self.graph.me()
        if not isinstance(me.get('id'),str) or me.get('userType')=='Guest':
            raise ApiError('An internal company account is required')
        self.user=me['id']
        # Authenticated own-name metadata supplies voice, never recipient authority.
        own_name=display_name(me.get('displayName'))
        self.authenticated_name=own_name
        self.account_name=self.behavior['display_name'] or own_name
        if own_name and not self.behavior['display_name'] and isinstance(getattr(self.ai,'config',None),dict):
            self.ai.config={**self.ai.config,'reply_behavior':{**self.behavior,'display_name':own_name}}
        self.store.bind(self.config['tenant_id'],self.user,utc(datetime.fromtimestamp(self.clock(),timezone.utc)))
        self.lanes.reclaim()   # A reconnect's bind re-queues 'generating' rows; an answer still running keeps its row.

    def _error(self,key,message):
        self.errors.pop(key,None)
        self.errors[key]=message
        while len(self.errors)>DIAGNOSTIC_ENTRIES:self.errors.popitem(last=False)

    def _turn_inputs(self,row,destination):
        """Fresh access checks precede all raw-context and media retrieval."""
        getter='get_chat_message' if destination['kind']=='chat' else 'get_channel_message';row['_owner_private_chat']=False
        if not callable(getattr(self.graph,getter,None)):
            # Historical injected offline graphs implement only text delivery.
            return (),()
        if self.config.get('allowed_users') and row['sender'] not in self.config['allowed_users']:
            self.store.update(row['key'],'rejected',last_error='Sender no longer enabled');return (),()
        if destination['kind']=='channel' and not self.behavior['channel_mentions']:
            self.store.update(row['key'],'ignored',last_error='Channel replies disabled');return (),()
        require_mention,chat=destination['kind']=='channel',None
        if destination['kind']=='chat':
            chat=self.graph.get_chat(destination['chat_id'])
            policy=chat_policy(chat.get('chatType'),chat,self.behavior) if isinstance(chat,dict) else None
            if not isinstance(chat,dict) or chat.get('id')!=destination['chat_id'] or chat_policy(chat.get('chatType')) is None:
                raise ApiError('Conversation type unavailable')
            if policy is None or not self.behavior[policy['setting']]:   # Off for this kind, or ignored by its topic.
                self.store.update(row['key'],'ignored',last_error='Conversation replies disabled');return (),()
            require_mention=policy['requires_mention']
        allowed=self._current_members(destination)
        if row['sender'] not in allowed:
            self.store.update(row['key'],'rejected',last_error='Conversation membership no longer permitted')
            return (),()
        try:original=self._message(destination,row['source_id'])
        except ApiError as error:
            if error.status in (403,404,410):
                self.store.update(row['key'],'ignored',last_error='Original message is no longer accessible')
                return (),()
            raise
        if (not isinstance(original,dict) or original.get('id')!=row['source_id']
                or ((original.get('from') or {}).get('user') or {}).get('id')!=row['sender']
                or original.get('deletedDateTime')
                or original.get('messageType','message')!='message'):
            self.store.update(row['key'],'ignored',last_error='Original message changed or is unavailable')
            return (),()
        original_text=text_body(original) or (IMAGE_QUESTION if has_visual_content(original) else '');row['_source_created']=original.get('createdDateTime')   # Teams' own time (owner_send N5)
        if original_text!=row['question']:
            self.store.update(row['key'],'ignored',last_error='Original message changed; retained inference withheld')
            return (),()
        previous=self.store.source_guard(row['key'])
        if (any(item['id']!=row['source_id'] for item in previous or ())
                and not self._fresh_source(row,destination,original=original)):
            # A retained native completion is bound to its old parent context.
            # Do not replace that proof and then restore it under another parent.
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT)
            return (),()
        addressing=self._addressing(original,destination,require_mention,allowed)
        if addressing['route']=='denied':
            self.store.update(row['key'],'ignored',last_error='Source no longer mentions you');return (),()
        known=addressing['parent_known']
        try:self.store.request_parent(row['key'])
        except StateError:
            directory=getattr(self.knowledge,'action_state',None)
            if directory is not None:
                from .action_state import retained_attempt,ActionStateError
                try:attempted,_=retained_attempt(directory,row['key'])
                except ActionStateError:attempted=True
                if attempted:known=False  # Historical cached work has no new-context grant.
        try:self.store.bind_request_parent(row['key'],addressing['parent_key'],known=known)
        except StateError:
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT)
            return (),()
        row['_explicit_mention']=mentioned(original,self.user)
        row['_explicit_reply']=addressing['route']=='bot_reply'
        row['_owner_private_chat']=owner_inbox.note_owner_chat(self.store,owner_inbox.turn_flag(chat,allowed,original,self.user,self.behavior.get('native_owner_user_ids',())),destination,row)   # M6
        snapshots=[{'id':original['id'],'revision':source_revision(original)}]
        parent=addressing['parent']
        parent_id=(addressing['reference']['id'] or
                   (destination.get('parent_id') if destination['kind']=='channel' else None))
        if parent is None and isinstance(parent_id,str) and parent_id and parent_id!=row['source_id']:
            try:candidate=self._message(destination,parent_id)
            except ApiError:candidate={}
            candidate_sender=((candidate.get('from') or {}).get('user') or {}).get('id') if isinstance(candidate,dict) else None
            if (candidate_sender in allowed and candidate.get('id')==parent_id and not candidate.get('deletedDateTime')
                    and not candidate.get('lastEditedDateTime') and not blocks_request(text_body(candidate))
                    and not contains_sensitive_material(text_body(candidate))):parent=candidate
        if parent is not None:
            snapshots.append({'id':parent['id'],'revision':source_revision(parent)})
            if blocks_request(text_body(parent)) or contains_sensitive_material(text_body(parent)):parent=None
        # The brain reads every recent message in this chat, answered or not (bounded by MAX_CONTEXT_MESSAGES).
        context=[]
        try:
            previous=[]
            seen=set()
            try:
                recent=(self.graph.message_context(destination) if callable(getattr(self.graph,'message_context',None))
                        else self._recent(destination,since=utc(timestamp(row['created'])-timedelta(days=1))))
            except ApiError:recent=[]
            summaries=(owner_inbox.summary_ids(self.store,row['conversation'],[item.get('id') for item in ([parent] if parent else [])+recent if isinstance(item,dict)])   # H1
                       |engine_rows.own_ids(self.store,row['conversation'],([parent] if parent else [])+recent,self.user))   # N2: engine-made sends
            for item in ([parent] if parent else [])+recent:
                if not isinstance(item,dict):continue
                identity=item.get('id') if isinstance(item,dict) else None
                if identity in summaries:parent=None if parent is not None and identity==parent['id'] else parent
                if identity in seen or identity in summaries:continue
                seen.add(identity)
                sender=((item.get('from') or {}).get('user') or {}).get('id')
                if (sender not in allowed or item.get('id')==row['source_id'] or item.get('deletedDateTime')
                        or item.get('messageType','message')!='message'):
                    continue
                try:created=timestamp(item.get('createdDateTime'))
                except (ValueError,TypeError):continue
                if created>=timestamp(row['created']):continue
                text=text_body(item)
                if blocks_request(text) or contains_sensitive_material(text):continue
                if not text:continue
                turn={'role':'assistant' if sender==self.user else 'user','content':text[:4000]}
                if require_mention or (chat or {}).get('chatType') in ('group','meeting'):turn['speaker']=display_name(((item.get('from') or {}).get('user') or {}).get('displayName')) or 'Work participant'
                if parent is not None and identity==parent['id']:turn['reply_parent']=True
                previous.append((created,turn))
            ordered=sorted(previous,key=lambda value:value[0])
            selected=ordered[-MAX_CONTEXT_MESSAGES:]
            explicit=next((entry for entry in ordered if entry[1].get('reply_parent')),None)
            if explicit is not None and explicit not in selected:
                selected=[explicit,*selected[-(MAX_CONTEXT_MESSAGES-1):]]
            context=[item for _,item in selected]
        except ApiError:
            context=[]
        images=()
        visual=has_visual_content(original)
        unavailable=False
        if self.behavior['image_analysis']:
            images,unavailable=load_message_images(self.graph,destination,original)
            if not visual and parent is not None:
                images,unavailable=load_message_images(self.graph,destination,parent)
        elif visual:unavailable=True
        if unavailable:
            context.append({'role':'user','content':'[An attached image could not be retrieved. Only actually supplied image inputs are visible.]'})
        row['_attached_file_text']=read_attached(self.graph,destination,original,self.behavior,context)   # W3: memory only
        self.store.source_guard(row['key'],snapshots)
        selected=context[-MAX_CONTEXT_MESSAGES:]
        explicit=next((item for item in context if item.get('reply_parent')),None)
        if explicit is not None and explicit not in selected:selected=[explicit,*selected[-(MAX_CONTEXT_MESSAGES-1):]]
        return images,tuple(selected)


    def _reply(self,row):
        """(reply, provider) or a Pending answer: one path, the brain (local AI CLI) answers every message with full context."""
        self.store.update(row['key'],'generating',action='reply',reaction='')
        if row['question']==WITHHELD or blocks_request(row['question']):   # Owner, 2026-12-12: unanswered, shown in History.
            self.store.update(row['key'],'ignored',question=WITHHELD,last_error=owner_inbox.SECRET_QUESTION)
            return None,row.get('provider')
        history=self.store.history(row['conversation'],row['sender'],turns=self.behavior['memory_turns'],exclude_key=row['key'])
        images,context=voice_intake.turn_inputs(self,row,json.loads(row['destination']))   # A voice turn: fresh facts only.
        files=row.pop('_attached_file_text',[])   # Transient: one answer; never stored, logged or cached.
        row['_images']=bool(images);row['_privacy_context']=context
        if self.store.get(row['key'])['state'] in ('ignored','rejected'):return None,row.get('provider')
        directory=getattr(self.knowledge,'action_state',None)
        if directory is not None:
            from .execution_state import inspect_context
            execution=inspect_context(directory,row['key'],row['sender'])
            self.store.record_execution_mode(row['key'],execution.get('read_only') is not False)
        try:
            cached=(self.ai.native_cached_completion(self.knowledge,row['key'],row['question'],images=images)
                    if callable(getattr(self.ai,'native_cached_completion',None)) else None)
        except ProviderError:
            row['_native_restore_failed']=True  # N9: never re-queue an unrestorable retained completion.
            raise
        if (cached is not None and not row.get('_native_restore_failed')
                and retained_from_older_build(cached[2]) and self._discard_retained_native(row['key'])):
            cached=None  # Produced by an older build and no owner action recorded: run fresh once on this build.
        if cached is not None and cached[2].get('held'):
            cached=None  # investigate applies startup recovery and owner/coworker hold policy, even on restoration.
        if cached is not None:
            row['_native_cached_result']=cached
            retained_provider=cached[2].get('provider')
            provider=retained_provider if retained_provider in ('codex','claude') else row.get('provider')
            self.store.update(row['key'],'generating',provider=provider,reply_route='project')
            return Pending(row,history,{'project_related':True},provider,{'images':images,'context':context})
        provider=self.ai.pin(row.get('provider'))
        self.store.update(row['key'],'generating',provider=provider)
        inputs={}
        if images:inputs['images']=images
        if context:inputs['context']=context
        if files:inputs['attached_file_text']=files
        if self.behavior.get('conversation_learning',True) and callable(getattr(self.store,'learned_context',None)):
            learned=self.store.learned_context(row['conversation'],row['sender'],row['question'],
                exclude_key=row['key'],exclude_history=history)
            if learned:inputs['learned_context']=learned
            if callable(getattr(self.store,'native_project_context',None)):
                project_context=self.store.native_project_context(row['conversation'],row['sender'],row['question'],exclude_key=row['key'])
                if project_context:inputs['project_context']=project_context
        lessons=self.learning.for_reply(row) if self.learning is not None else []   # Answer generation only, never classify.
        if (confirmed:=owner_sends.before_classify(self,row,provider)) is not None:return confirmed   # The owner's Teams yes.
        # The model's own first read: engagement, private asks and whether the message needs work.
        verdict=self.ai.classify(row['question'],history,**inputs)
        if self._produced_by(provider)!=provider:
            provider=self._produced_by(provider)
            self.store.update(row['key'],'generating',provider=provider)
        if (command:=owner_sends.after_classify(self,row,verdict,provider)) is not None:return command   # send_to: owner rows only
        if verdict.get('private_ask','none')!='none':   # M2: before general chat and engagement; never a native run.
            return owner_inbox.private_pending(self,row,verdict,provider,history,inputs)
        self.store.update(row['key'],'generating',reply_route='project' if verdict.get('project_related') is True else 'general')
        if verdict.get('project_related') is not True and not self.behavior['general_chat']:
            return None,provider
        engagement=engagement_action(verdict,self.behavior,
                                     explicit_mention=row.get('_explicit_mention',False),explicit_reply=row.get('_explicit_reply',False))
        if engagement['action']=='ignore':
            self.store.update(row['key'],'ignored',last_error='Conversation does not need an automatic reply')
            return None,provider
        if engagement['action']=='react':
            self.store.update(row['key'],'generating',action='react',reaction=engagement['reaction'])
            return engagement['reaction'],provider
        inputs['reply_lessons']=lessons
        if not progress_eligible(row['question'],verdict,self.auto_send and self.behavior['acknowledgement']):
            return Pending(row,history,verdict,provider,inputs)
        delay=self.behavior['acknowledgement_delay']
        if isinstance(delay,bool) or not isinstance(delay,(int,float)) or not 0<=delay<=60:raise ValueError('Invalid progress delay')
        return Pending(row,history,verdict,provider,inputs,progress=delay)

    def _produced_by(self,provider,result=None):
        """The provider that produced the inference after any failover: an answer reads its own result (each lane has
        its own provider copy); classify, on the main thread, reads the main provider's selection."""
        selected=(getattr(result,'provider',None) if result is not None
                  else getattr(self.ai,'selected_provider',None) if isinstance(self.ai,LocalAI) else None)
        return selected if selected in ('codex','claude') else provider

    def _answer(self,row,history,verdict,provider,*,images=(),context=(),learned_context=(),project_context=(),reply_lessons=(),
                attached_file_text=(),ai=None,tool_free=False,inbox_messages=None,owner_send=None):
        """The brain's reply on an answer lane: no SQLite or Graph operations here. Only secrets stop what it wrote.

        ai is the lane's own provider copy. tool_free is the quick answer while a task runs: the same answer prompt with
        no tools and no native run; it has no tool evidence, so grounding judges every project claim in it.
        """
        ai=self.ai if ai is None else ai
        if owner_send is not None:return owner_sends.draft(ai,row,owner_send,provider,tool_free)   # The previewed draft (H3).
        if inbox_messages is not None and not tool_free:raise owner_inbox.HeldReply(owner_inbox.QUICK_UNAVAILABLE)   # M2
        result=()   # A retained completion without a review keeps its provider.
        try:
            if row.get('_native_cached_result') is not None:
                answer,sources,metadata=row['_native_cached_result']
                if callable(getattr(ai,'review_native',None)):
                    result=ai.review_native(row['question'],history,answer,sources,metadata)
                    answer,sources=result
            else:
                inputs={key:value for key,value in (('images',images),('context',context),('learned_context',learned_context),
                                                   ('project_context',project_context),('attached_file_text',attached_file_text),
                                                   ('inbox_messages',inbox_messages)) if value}
                if tool_free:
                    result=ai.answer_without_tools(row['question'],history,**inputs)
                else:
                    if callable(getattr(self.knowledge,'bind_requester',None)):
                        from .atlassian_actions import teams_message_link
                        self.knowledge.bind_requester(row['key'],row.get('sender_name') or '',teams_message_link(row.get('destination'),row.get('source_id')))
                    from .native_agent import native_requester
                    result=ai.investigate(row['question'],self.knowledge,history,**inputs,request_id=row['key'],
                        **({'reply_lessons':reply_lessons} if reply_lessons else {}),
                        conversational=verdict.get('needs_execution') is False,
                        browser_required=verdict.get('needs_browser'),
                        needed_accounts=verdict.get('needed_accounts',()),
                        requester=native_requester(row,json.loads(row['destination']),self.user,self.behavior.get('native_owner_user_ids',())))
                answer,sources=result
                row.update(_evidence=sources,_native=getattr(result,'native',False) is True,_tool_free=tool_free or getattr(result,'tool_free',False) is True,   # Memory only,
                           _observed=tuple(getattr(result,'observed',()) or ()))   # never persisted or logged.
            provider=self._produced_by(provider,result)
        except Exception as error:
            if note_of(error):row['_provider_diagnostic']=note_of(error)[:200]   # Owner-only: desktop History, never Teams.
            raise
        if note_of(result):row['_provider_diagnostic']=note_of(result)[:200]
        if not isinstance(answer,dict) or answer.get('decision') not in ('answer','general','clarify','banter','blocked'):
            raise ValueError('Invalid decision')
        body=answer.get('reply','').strip() if isinstance(answer.get('reply'),str) else ''
        row['_decision']=answer['decision']
        if not body or len(body)>4000:
            raise ValueError('Invalid reply')
        body=canonical_reply(body,answer.get('source_ids') or [])
        if not body:raise ValueError('Empty formatted reply')
        if contains_sensitive_material(body):   # The outgoing secret / known-token filter applies to every reply.
            raise SensitiveOutput('Drafted reply contained possible credentials.')
        return body,provider

    def _from_owner(self,row):
        """The owner himself: the signed-in account or one of his configured other accounts."""
        return row.get('sender') in {self.user,*self.behavior.get('native_owner_user_ids',())} - {None}

    def _discard_retained_native(self,message_key):
        """Forget a retained native completion for one fresh run, only when its request recorded no owner action."""
        directory=getattr(self.knowledge,'action_state',None)
        if directory is None:return False
        from .action_state import ActionStateError,discard_native_completion
        try:return discard_native_completion(directory,message_key)
        except (ActionStateError,OSError,ValueError):return False

    def _remember_native_learning(self,message_key):
        from .lesson_learner import remember_native_learning
        remember_native_learning(self,message_key)

    def process(self,limit=5,wait=True):
        """Answer pending rows on the two answer lanes (lanes.py); wait=False returns while a task run continues."""
        self.lanes.process(limit,wait)

    def _complete(self,row,destination,outcome):
        """Main thread: keep a finished answer as prepared and send it."""
        body,provider=outcome
        if (saved:=self.store.get(row['key']))['state'] in ('ignored','rejected'):return
        if body is None:
            self.store.update(row['key'],'ignored',last_error='General chat disabled in reply settings')
            return
        values={'reply':body,'provider':provider,'last_error':row.get('_provider_diagnostic')}
        if row.get('_reply_route'):values['reply_route']=row['_reply_route']
        if not owner_sends.record(self,row):return   # Another open draft: this preview is held, never sent.
        self.store.update(row['key'],'prepared',**values)
        row.update(reply=body,state='prepared',reply_route=values.get('reply_route',saved['reply_route']))   # H3
        self._send(row,destination)
        self._remember_native_learning(row['key'])

    def _failed(self,row,error):
        """Internal/raw provider/source exceptions never become a Teams reply or console secret."""
        saved=self.store.get(row['key'])
        if saved and saved['state'] in ('sending','uncertain'):
            self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,last_error='Delivery reconciliation unavailable')
        elif isinstance(error,(SensitiveOutput,owner_inbox.HeldReply)):   # M1: before every retry or re-run branch.
            self.store.update(row['key'],'rejected',reply=None,next_attempt=0,last_error=owner_inbox.held_reason(error))
        elif row['state']=='prepared':
            reason=('Reply privacy check unavailable; retry scheduled'
                    if isinstance(error,(ReplyPrivacyUnavailable,PrivacyRegistryUnavailable)) else 'Reply delivery deferred')
            self.store.update(row['key'],'prepared',next_attempt=self.clock()+120,last_error=reason)
        elif isinstance(error,NativeWithheld):
            # A coworker's run that produced no reply he may see: nothing is sent, the owner's History has why.
            self.store.update(row['key'],'rejected',reply=None,next_attempt=0,last_error=str(error)[:200])
        elif row.get('_native_cached_result') is not None or row.get('_native_restore_failed'):
            # N9: a retained native completion that fails restore or final reply validation once is
            # discarded and run fresh ONCE when its request recorded no owner action; otherwise (or on
            # the second failure) it is held for the owner, since re-queueing would loop forever.
            if self._discard_retained_native(row['key']):
                self.store.update(row['key'],'queued',next_attempt=0,last_error=NATIVE_RETAINED_RERUN)
            else:
                self.store.update(row['key'],'rejected',reply=None,next_attempt=0,last_error=NATIVE_RETAINED_REJECTED)
        else:
            state,reason=generation_failure(error,row.get('last_error'))
            self.store.update(row['key'],state,next_attempt=0 if state=='rejected' else self.clock()+min(900,60*(row['attempts']+1)),
                              last_error=reason)

    def cycle(self):
        if self.user is None:self.initialize()
        try:
            self.poll_chats()
            self.errors.pop('chats',None)
        except ApiError:
            self._error('chats','Teams chat discovery unavailable')
        self.poll_channels()
        self.process(self.config.get('max_replies_per_cycle',5))
        self.store.prune()
        return {'delivery':self.store.counts(),'degraded':sorted(set(self.errors.values()))}
