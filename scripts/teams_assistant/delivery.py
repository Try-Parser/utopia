"""Delivery: the last checks before a Teams message or reaction leaves, the send itself and its reconciliation.

The Assistant composes one Delivery and keeps its old method names as thin delegates. Calls to the names
callers and tests replace on the Assistant (_can_send, _send_reaction, _fresh_source) and every intake read go
THROUGH the Assistant, so a replacement there still intercepts. Config, behavior, user, graph, store, clock,
knowledge, ai and learning are read through the Assistant on every use, never copied.
"""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import re

from .graph import ApiError
from .privacy import WITHHELD, blocks_request, contains_sensitive_material, refresh_known_secrets
from .formatting import canonical_reply, text_body, timestamp, utc
from .conversation import REACTIONS
from .native_agent import MAX_CONTEXT_MESSAGES
from .media import IMAGE_QUESTION, has_visual_content
from .chat_policy import chat_policy
from .state import STALE_REPLY_CONTEXT, StateError
from .intake import mentioned, source_revision, through_assistant
from . import grounding, answer_age, owner_inbox, engine_rows
from .resource_limits import SENT_ID_CANDIDATES
from .membership import TrustedMembers

_UNOBSERVED = object()
ALREADY_ANSWERED = 'Already answered in Teams'
MEMBERSHIP_FAILURE_LIMIT = 3   # Consecutive failed member checks before a finished reply is dropped (owner, 2026-12-12).
MEMBERSHIP_RETRY_SECONDS = 120
MEMBERSHIP_REFUSALS = (*TrustedMembers.REFUSALS, 'sender_missing', 'member_check_failed')
_MEMBERSHIP_RETRY = re.compile(r'Recipient membership check failed \([a-z_]+\); retry scheduled, failure ([0-9]+) of ')
# A retried reply's memory-only grounding facts and owner note (never stored); held for its next send, bounded.
HELD_FACT_KEYS = ('_decision','_tool_free','_evidence','_native','_native_cached_result','_observed','_images','_provider_diagnostic')
MAX_HELD_FACTS = 64
FACTS_LOST = 'Reply facts lost during the member-check retry; regenerating before any send'


def source_content_matches(row,message):
    if (not isinstance(message,dict) or message.get('id')!=row['source_id']
            or ((message.get('from') or {}).get('user') or {}).get('id')!=row['sender']
            or message.get('deletedDateTime') or message.get('messageType','message')!='message'):
        return False
    content=text_body(message) or (IMAGE_QUESTION if has_visual_content(message) else '')
    if row['question']==WITHHELD:return blocks_request(content)
    return content==row['question']


def voice_text(row):
    """The posted text: a voice turn names its spoken question; any other row posts its reply unchanged."""
    from .voice_intake import posted_text
    return posted_text(row)


def voice_held(row,text):
    """A voice answer goes to the owner unseen by any draft review: hidden characters hold it (like a briefing)."""
    from .voice_intake import is_voice
    from .lessons import hidden_characters
    return is_voice(row) and hidden_characters(text.replace('\n',' '))


def natural_acknowledgement(question,suggestion,recent,config):
    """The classifier's own short progress note, used once per conversation; only shape and secrets are checked."""
    def key(text):return re.sub(r'\W+',' ',text.casefold()).strip()
    if not isinstance(suggestion,str):return None
    text=canonical_reply(suggestion)
    if (not text or len(text)>240 or '\n' in text or key(text) in {key(item) for item in recent}
            or contains_sensitive_material(text)):return None
    return text


class Delivery:
    config, behavior, user = through_assistant('config'), through_assistant('behavior'), through_assistant('user')
    graph, store, clock = through_assistant('graph'), through_assistant('store'), through_assistant('clock')
    knowledge, ai, learning = through_assistant('knowledge'), through_assistant('ai'), through_assistant('learning')
    auto_send = through_assistant('auto_send')

    def __init__(self, assistant):
        self.assistant = assistant
        self.held_facts = OrderedDict()   # key -> HELD_FACT_KEYS values; main thread only.

    def _stale_source(self,row,reason,snapshots,*,retry=False):
        if any(item['id']!=row['source_id'] for item in snapshots or ()):
            # Re-observation must not erase parent evidence and revive an old
            # native completion under a same-text, different-context request.
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT)
        else:
            values={'next_attempt':self.clock()+60} if retry else {}
            self.store.update(row['key'],'ignored',last_error=reason,**values)
        return False

    def fresh_source(self,row,destination,*,original=_UNOBSERVED):
        """Do not send an answer to content changed while inference was running."""
        getter='get_chat_message' if destination['kind']=='chat' else 'get_channel_message'
        if not callable(getattr(self.graph,getter,None)):return True
        if original is _UNOBSERVED:
            try:original=self.assistant._message(destination,row['source_id'])
            except ApiError as error:
                if error.status not in (403,404,410):raise
                self.store.update(row['key'],'ignored',last_error='Original message is no longer accessible')
                return False
        snapshots=self.store.source_guard(row['key'])
        # A retained row may have a withheld question (a secret value). Its original
        # authenticated content hash still validates the exact source safely.
        known_primary=next((s for s in snapshots or () if s['id']==row['source_id']),None)
        matching=source_content_matches(row,original)
        if row['question']==WITHHELD and known_primary and isinstance(original,dict):
            matching=source_revision(original)==known_primary['revision']
        if not matching:
            return self._stale_source(row,'Source changed before delivery',snapshots,retry=True)
        require_mention=destination['kind']=='channel'
        if destination['kind']=='chat':
            chat=self.graph.get_chat(destination['chat_id'])
            policy=chat_policy(chat.get('chatType'),chat,self.behavior) if isinstance(chat,dict) else None
            if (not isinstance(chat,dict) or chat.get('id')!=destination['chat_id']
                    or chat_policy(chat.get('chatType')) is None):
                raise ApiError('Conversation type unavailable; reply withheld')
            if policy is None:return self._stale_source(row,'Conversation ignored by its topic',snapshots)
            require_mention=policy['requires_mention']
        addressing=self.assistant._addressing(original,destination,require_mention,self.assistant._current_members(destination))
        if addressing['route']=='denied':
            reason='Source no longer addresses you' if row.get('_explicit_reply') else 'Source no longer mentions you'
            return self._stale_source(row,reason,snapshots)
        try:parent_matches=self.store.request_parent(row['key'],require_known=False)==addressing['parent_key']
        except StateError:parent_matches=False
        if not parent_matches:
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT)
            return False
        row['_explicit_mention']=mentioned(original,self.user)
        row['_explicit_reply']=addressing['route']=='bot_reply'
        if row.get('action')=='react':row['_source_owner_reaction']=self._owner_reaction(original,self.user)
        if (row['_explicit_reply'] and row.get('action')!='react'
                and not any(item['id']==addressing['parent']['id'] for item in snapshots or ())):
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT);return False
        if snapshots is None and has_visual_content(original) and original.get('lastEditedDateTime'):
            self.store.update(row['key'],'ignored',next_attempt=self.clock()+60,last_error='Source changed before delivery');return False
        for snapshot in snapshots or ():
            try:
                current=(original if snapshot['id']==row['source_id'] else
                         addressing['parent'] if addressing['parent'] is not None and snapshot['id']==addressing['parent']['id'] else
                         self.assistant._message(destination,snapshot['id']))
            except ApiError as error:
                if error.status not in (403,404,410):raise
                current={}
            if source_revision(current)!=snapshot['revision']:
                return self._stale_source(row,'Source changed before delivery',snapshots,retry=True)
        return True

    @staticmethod
    def _owner_reaction(message,user):
        values=message.get('reactions',[]) if isinstance(message,dict) else []
        if not isinstance(values,list):raise ApiError('Message reaction state unavailable')
        aliases={'like':'👍','heart':'❤','laugh':'😆','surprised':'😮','sad':'😢','celebrate':'🎉'}
        for value in values:
            if not isinstance(value,dict):continue
            identity=value.get('user',{})
            identity=identity.get('user',{}) if isinstance(identity,dict) else {}
            if isinstance(identity,dict) and identity.get('id')==user:
                reaction=value.get('reactionType')
                return aliases.get(reaction,reaction.replace('\ufe0f','') if isinstance(reaction,str) else '?')
        return None

    def reconcile(self,row,destination):
        if row.get('action')=='react':
            if destination['kind']=='chat':allowed=self.assistant._trusted_members(destination['chat_id'],refresh=True)
            else:allowed=self.assistant._trusted_channel_members(destination['team_id'],destination['channel_id'])
            if row['sender'] not in allowed:
                self.store.update(row['key'],'rejected',last_error='Reaction membership no longer permitted');return
            original=self.assistant._message(destination,row['source_id'])
            if original.get('id')!=row['source_id']:raise ApiError('Reaction source identity unavailable')
            existing=self._owner_reaction(original,self.user)
            if existing==row.get('reaction'):
                self.store.update(row['key'],'sent',last_error=None)
            elif existing is not None:
                self.store.update(row['key'],'ignored',last_error='Owner reaction changed; no automatic replacement')
            else:
                self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,last_error='Reaction outcome still unknown; automatic retry withheld')
            return
        matches=[]
        since=utc(datetime.fromtimestamp((row['sending_at'] or timestamp(row['created']).timestamp())-600,timezone.utc))
        for message in self.assistant._recent(destination,since=since):
            sender=(message.get('from') or {}).get('user') or {}
            try:
                created=timestamp(message.get('createdDateTime')).timestamp()
            except (ValueError,TypeError):continue
            if sender.get('id')==self.user and text_body(message)==row['reply'] and abs(created-(row['sending_at'] or 0))<=600:
                matches.append(message)
        if len(matches)==1:
            self.store.update(row['key'],'sent',response_id=matches[0].get('id'),last_error=None)
        elif engine_rows.unknown_after_window(row,self.clock()):   # N1: settled after its window, never resent.
            self.store.update(row['key'],'rejected',next_attempt=0,last_error=engine_rows.UNKNOWN_OUTCOME)
        else:
            self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,last_error='Delivery outcome still unknown; automatic resend withheld')

    def can_send(self,row,destination):
        if self.config.get('allowed_users') and row['sender'] not in self.config['allowed_users']:
            self.store.update(row['key'],'rejected',last_error='Sender no longer enabled');return False
        if not self.behavior['general_chat']:
            saved=self.store.get(row['key'])
            route=saved.get('reply_route') if saved else None
            if route=='general':
                self.store.update(row['key'],'ignored',last_error='General chat disabled in reply settings')
                return False
            if route not in ('project','blocked',owner_inbox.ROUTE):
                self.store.update(row['key'],'prepared',next_attempt=self.clock()+300,
                    last_error='Retained reply topic unknown; held for review or general-chat re-enable')
                return False
        # Settings can narrow an already retained reply after a restart. Recheck
        # its actual conversation type before either progress or final delivery.
        permitted=True
        if destination['kind']=='channel':
            permitted=self.behavior['channel_mentions']
        elif not (self.behavior['direct_messages'] and self.behavior['group_mentions']):
            chat=self.graph.get_chat(destination['chat_id'])
            policy=chat_policy(chat.get('chatType'),chat,self.behavior) if isinstance(chat,dict) else None
            if (not isinstance(chat,dict) or chat.get('id')!=destination['chat_id']
                    or chat_policy(chat.get('chatType')) is None):
                raise ApiError('Conversation type unavailable; reply withheld')
            permitted=policy is not None and self.behavior[policy['setting']]   # None: ignored by its topic.
        if not permitted:
            self.store.update(row['key'],'ignored',last_error='Replies disabled for this conversation type')
            return False
        if destination['kind']=='channel':
            channel=next((item for item in self.assistant.approved_channels()
                if item['team_id']==destination['team_id'] and item['channel_id']==destination['channel_id']),None)
            if channel is None or row['sender'] not in set(channel.get('allowed_users',[])):
                self.store.update(row['key'],'rejected',last_error='Channel recipient no longer configured');return False
        if destination['kind']=='chat':
            allowed=self.assistant._trusted_members(destination['chat_id'],refresh=True)
            if row['sender'] not in allowed:
                return self._membership_refused(row,'sender_missing' if allowed else getattr(allowed,'refusal',None))
        if destination['kind']=='channel' and row['sender'] not in self.assistant._trusted_channel_members(destination['team_id'],destination['channel_id']):
            self.store.update(row['key'],'rejected',last_error='Channel membership no longer permitted')
            return False
        if ((self.store.get(row['key']) or {}).get('reply_route')==owner_inbox.ROUTE
                and not owner_inbox.still_private(self.assistant,row,destination)):   # Fresh chat type and members.
            self.store.update(row['key'],'rejected',reply=None,next_attempt=0,last_error=owner_inbox.NOT_PRIVATE)
            return False
        if self.owner_answered(row,destination):return False
        if not engine_rows.engine_made(row) and not self.assistant._fresh_source(row,destination):return False   # voice: no Graph source
        directory=getattr(self.knowledge,'action_state',None)
        if directory is not None:
            from .execution_state import inspect_context
            current=inspect_context(directory,row['key'],row['sender'])
            if current.get('read_only') is not False and self.store.get_meta('execution-mode:'+row['key'])!='read_only':
                # A hold appeared after this draft's clean inference (or its
                # old draft has no provenance). Regenerate only through the
                # normal read-only path; never resend/replay its old actions.
                self.store.update(row['key'],'queued',reply=None,next_attempt=self.clock()+1,
                                  last_error='Prior execution changed; read-only reconciliation required')
                return False
        return True

    def _membership_refused(self,row,reason):
        """Never send while the member check fails; a finished reply is retried before it is dropped.

        One failed member read (a Graph record briefly missing a field) no longer discards a reply, while a chat whose
        membership really changed still ends rejected after MEMBERSHIP_FAILURE_LIMIT consecutive failed checks.
        """
        reason=reason if reason in MEMBERSHIP_REFUSALS else 'member_check_failed'
        saved=self.store.get(row['key']) or {}
        if saved.get('state')=='generating':return False   # A progress note: the finished reply is checked again.
        match=_MEMBERSHIP_RETRY.match(saved.get('last_error') or '') if saved.get('state')=='prepared' else None
        failures=1+(int(match.group(1)) if match else 0)
        if saved.get('state')!='prepared' or failures>=MEMBERSHIP_FAILURE_LIMIT:
            self.held_facts.pop(row['key'],None)
            self.store.update(row['key'],'rejected',next_attempt=0,last_error=f'Recipient membership no longer permitted ({reason})')
        else:
            self.held_facts.pop(row['key'],None)
            self.held_facts[row['key']]={key:row[key] for key in HELD_FACT_KEYS if key in row}
            while len(self.held_facts)>MAX_HELD_FACTS:self.held_facts.popitem(last=False)   # An evicted row counts as lost.
            self.store.update(row['key'],'prepared',next_attempt=self.clock()+MEMBERSHIP_RETRY_SECONDS,
                last_error=f'Recipient membership check failed ({reason}); retry scheduled, failure {failures} of {MEMBERSHIP_FAILURE_LIMIT}')
        return False

    def _restore_facts(self,row):
        """Merge a member-check retry's held facts into the row read back from the store; False when they are lost.

        A retry whose facts are gone (a restart during the wait, or eviction) is regenerated, never sent unjudged.
        """
        held=self.held_facts.pop(row['key'],None)
        saved=self.store.get(row['key']) or {}
        if saved.get('state')!='prepared' or not _MEMBERSHIP_RETRY.match(saved.get('last_error') or ''):
            return True   # Not a member-check retry: a fresh answer carries its own facts.
        if held is None:
            self.store.update(row['key'],'queued',reply=None,privacy_digest=None,next_attempt=self.clock(),last_error=FACTS_LOST)
            return False
        row.update(held)
        return True

    def owner_answered(self,row,destination):
        """True (row ignored) when the owner's own account wrote in this conversation after the row, from any client.

        Runs before a queued row is answered (lanes.py) and in every pre-send check (can_send). Self messages the
        assistant sent in this conversation (replies, acknowledgements; store.sent_ids) never count. A row whose own
        acknowledgement has an unknown outcome is left to its existing hold: that self message may be the ack.
        """
        if not self.config.get('pause_on_manual_reply',True):return False
        progress=self.store.progress_get(row['key'])
        if progress and progress['state'] in ('sending','uncertain'):return False
        recent=self.assistant._recent(destination,since=row['created'])
        candidates=list({message['id'] for message in recent
            if isinstance(message.get('id'),str) and message['id']
            and ((message.get('from') or {}).get('user') or {}).get('id')==self.user})
        automated=set()
        for offset in range(0,len(candidates),SENT_ID_CANDIDATES):
            automated.update(self.store.sent_ids(row['conversation'],destination=destination,
                candidate_ids=candidates[offset:offset+SENT_ID_CANDIDATES]))
        automated|=engine_rows.own_ids(self.store,row['conversation'],recent,self.user)   # N2: the bot's own unknown-outcome sends
        for message in recent:
            sender=(message.get('from') or {}).get('user') or {}
            try:
                after_source=timestamp(message.get('createdDateTime'))>timestamp(row['created'])
            except (ValueError,TypeError):continue
            if sender.get('id')==self.user and message.get('id') not in automated and after_source:
                self.store.update(row['key'],'ignored',last_error=ALREADY_ANSWERED)
                if self.learning is not None:self.learning.capture_owner_reply(row,destination,recent,message)
                return True
        return False

    def _settle_progress(self,row,destination):
        progress=self.store.progress_get(row['key'])
        if not progress:return True
        if progress['state']=='prepared':self.store.progress_update(row['key'],'cancelled');return True
        if progress['state'] not in ('sending','uncertain'):return True
        # A common acknowledgement is not a correlation identifier. An exact
        # self-authored match may be the owner's manual reply or an older ack.
        # Graph supplies no supported send-attempt identity after an unknown
        # POST result, so text/time cannot safely turn uncertainty into success.
        self.store.progress_update(row['key'],'uncertain',next_attempt=self.clock()+120,
            last_error='Progress delivery outcome unknown; final held and no automatic resend')
        return False

    def send_progress(self,row,destination,ready,suggestion=None):
        if (not self.auto_send or not self.behavior['acknowledgement'] or ready() or self.store.progress_get(row['key'])
                or engine_rows.engine_made(row)):return   # A voice turn has no Teams message to quote.
        text=(self.behavior['acknowledgement_text'] if self.behavior['acknowledgement_mode']=='fixed' else
              natural_acknowledgement(row['question'],suggestion,self.store.recent_progress(row['conversation']),self.config))
        if not text:return
        progress=self.store.progress_prepare(row,text)
        try:
            if not self.assistant._can_send(row,destination):
                self.store.progress_update(row['key'],'rejected')
                return
            if ready():
                self.store.progress_update(row['key'],'cancelled')
                return
            refresh_known_secrets()
            if contains_sensitive_material(progress['reply']):
                self.store.progress_update(row['key'],'cancelled',reply='[Protected progress withheld]',
                    last_error='Protected progress text withheld')
                return
            self.store.progress_update(row['key'],'sending',sending_at=self.clock())
            if destination['kind']=='chat':result=self.graph.send_chat_reply(destination['chat_id'],row['source_id'],progress['reply'])
            else:result=self.graph.send_channel(destination['team_id'],destination['channel_id'],destination['parent_id'],progress['reply'])
            if not isinstance(result.get('id'),str):raise ApiError('No progress message identity returned',uncertain=True)
            self.store.progress_update(row['key'],'sent',response_id=result['id'],last_error=None)
        except ApiError as error:
            self.store.progress_update(row['key'],'uncertain' if error.uncertain else 'cancelled',
                next_attempt=self.clock()+max(30,error.retry_after or 60),last_error='Progress delivery unavailable')
        except Exception:
            saved=self.store.progress_get(row['key'])
            if saved and saved['state'] in ('sending','uncertain'):
                self.store.progress_update(row['key'],'uncertain',next_attempt=self.clock()+120,last_error='Progress delivery outcome unknown')
            elif saved and saved['state']=='prepared':
                self.store.progress_update(row['key'],'cancelled',last_error='Progress privacy check unavailable')

    def _outgoing_privacy_context(self,row):
        if '_privacy_context' in row:
            return row['_privacy_context']
        getter=getattr(self.graph,'message_context',None)
        if not callable(getter):return ()
        try:
            messages=getter(json.loads(row['destination']))
        except ApiError:
            return ()
        context=[]
        summaries=(owner_inbox.summary_ids(self.store,row['conversation'],[item.get('id') for item in messages if isinstance(item,dict)])
                   |engine_rows.own_ids(self.store,row['conversation'],messages,self.user))
        for item in messages:
            if not isinstance(item,dict) or item.get('id')==row['source_id'] or item.get('id') in summaries:
                continue
            sender=((item.get('from') or {}).get('user') or {}).get('id')
            if not sender or item.get('deletedDateTime') or item.get('messageType','message')!='message':
                continue
            text=text_body(item)
            if not text or blocks_request(text) or contains_sensitive_material(text):
                continue
            try:created=timestamp(item.get('createdDateTime'))
            except (ValueError,TypeError):continue
            context.append((created,{'role':'assistant' if sender==self.user else 'user','content':text[:4000]}))
        return tuple(value for _,value in sorted(context,key=lambda entry:entry[0])[-MAX_CONTEXT_MESSAGES:])

    def send(self,row,destination):
        if not self._restore_facts(row):return
        if not self.auto_send:
            self.store.update(row['key'],'draft',last_error='Draft retained; no Teams message sent')
            return
        if not self._settle_progress(row,destination):
            self.store.update(row['key'],'prepared',next_attempt=self.clock()+120,last_error='Progress delivery unknown; final answer held for manual review')
            return
        saved=self.store.get(row['key'])
        if saved and saved['state'] in ('sent','sending','uncertain'):
            return
        if saved and saved.get('sending_at') is not None:
            self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,
                last_error='Earlier delivery requires reconciliation before any reply change')
            return
        if answer_age.skip_too_old(self.assistant,saved or row):return   # Again just before any send.
        if saved and saved.get('action')=='react':
            try:
                if self.assistant._can_send(row,destination):
                    if row.get('_explicit_mention') is True or row.get('_explicit_reply') is True:
                        if saved.get('response_id') is not None:
                            self.store.update(row['key'],'ignored',last_error='Retained response already has a delivery identity')
                        elif saved.get('sending_at') is not None:
                            self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,
                                last_error='Previous reaction outcome requires reconciliation')
                        elif row.get('_source_owner_reaction') is not None:
                            self.store.update(row['key'],'ignored',last_error='You already reacted; automatic replacement withheld')
                        else:
                            self.store.update(row['key'],'queued',reply=None,action='reply',reaction='',next_attempt=0,
                                last_error='Addressed message requires a written reply; regenerating unsent response')
                        return
                    self.assistant._send_reaction(saved,destination)
            except ApiError as error:self._reaction_failure(saved,error)
            return
        if not self.assistant._can_send(row,destination):return
        reviewed=grounding.review_outgoing(row,saved or row,store=self.store,ai=self.ai,behavior=self.behavior,
            knowledge=self.knowledge,privacy_context=self._outgoing_privacy_context)
        if self.store.get(row['key'])['state'] in ('draft','rejected'):return
        if reviewed and not self.assistant._can_send(row,destination):return
        # Fresh final gate also covers rotation during contextual review or membership/source checks.
        refresh_known_secrets()
        text=voice_text(row)   # A voice turn's exact posted text is stored before the POST (section 4).
        if contains_sensitive_material(text):   # Nothing is sent; History shows why (ADR 0055).
            self.store.update(row['key'],'rejected',reply=None,reply_route='blocked',privacy_digest=None,next_attempt=0,
                              last_error=owner_inbox.SENT_SECRET)
            return
        if voice_held(row,text):
            from .voice_intake import HELD
            self.store.update(row['key'],'rejected',reply=None,next_attempt=0,last_error=HELD);return
        self.store.update(row['key'],'sending',sending_at=self.clock(),**({'reply':text} if text!=row['reply'] else {}))
        try:
            if destination['kind']=='chat' and engine_rows.engine_made(row):
                result=self.graph.send_chat(destination['chat_id'],text)
            elif destination['kind']=='chat':
                result=self.graph.send_chat_reply(destination['chat_id'],row['source_id'],row['reply'])
            else:
                result=self.graph.send_channel(destination['team_id'],destination['channel_id'],destination['parent_id'],row['reply'])
            if not isinstance(result.get('id'),str):
                raise ApiError('No durable message identifier returned',uncertain=True)
            self.store.update(row['key'],'sent',response_id=result['id'],last_error=row.get('_provider_diagnostic'))
        except ApiError as error:
            if error.uncertain:
                self.store.update(row['key'],'uncertain',next_attempt=self.clock()+30,last_error='Delivery outcome unknown; reconciling')
            elif error.status in (401,403):
                self.store.update(row['key'],'prepared',sending_at=None,next_attempt=self.clock()+300,last_error='Teams authorization unavailable')
            else:
                rejected=(type(error.status) is int and 400<=error.status<500 and error.status!=408)
                values={'sending_at':None} if rejected else {}
                self.store.update(row['key'],'prepared',next_attempt=self.clock()+max(30,error.retry_after or 60),last_error='Teams delivery deferred',**values)

    def send_reaction(self,row,destination):
        reaction=row.get('reaction')
        if reaction not in REACTIONS:raise ValueError('Invalid retained reaction')
        if not self.behavior['reactions'] or not self.behavior['selective_replies']:
            self.store.update(row['key'],'ignored',last_error='Reactions disabled in reply settings');return
        original=self.assistant._message(destination,row['source_id'])
        if not self.assistant._fresh_source(row,destination,original=original):return
        existing=self._owner_reaction(original,self.user)
        if existing is not None:
            self.store.update(row['key'],'sent' if existing==reaction else 'ignored',
                last_error=None if existing==reaction else 'You already reacted; automatic replacement withheld')
            return
        self.store.update(row['key'],'sending',sending_at=self.clock())
        try:
            self.graph.set_message_reaction(destination,row['source_id'],reaction)
            self.store.update(row['key'],'sent',last_error=None)
        except ApiError as error:
            self._reaction_failure(row,error)

    def _reaction_failure(self,row,error):
        if not error.uncertain and error.status in (400,403,404,405,410,422,501):
            self.store.update(row['key'],'ignored',last_error='Reaction unavailable for this message; no automatic retry')
        else:
            rejected=(not error.uncertain and type(error.status) is int and 400<=error.status<500 and error.status!=408)
            values={'sending_at':None} if rejected else {}
            self.store.update(row['key'],'uncertain' if error.uncertain else 'prepared',
                next_attempt=self.clock()+max(300 if error.status==401 else 30,error.retry_after or 60),
                last_error='Reaction outcome unknown; reconciling' if error.uncertain else 'Reaction delivery deferred',**values)
