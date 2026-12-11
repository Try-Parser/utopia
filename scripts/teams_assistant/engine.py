"""Conversational replies with protected data, fixed recipients and durable recovery."""
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from html.parser import HTMLParser
from urllib.parse import urlsplit
import hashlib
import json
import re
import time

from .graph import ApiError
from .membership import MembershipPolicy
from .privacy import (REFUSAL, WITHHELD, blocks_request, contains_sensitive_material,
                      refresh_known_secrets, reply_privacy_digest, PrivacyRegistryUnavailable, REPLY_PRIVACY_VERSION)
from .provider import NativeWithheld, SensitiveOutput, ReplyPrivacyUnavailable
from .behavior import reply_behavior
from .provider import ProviderError, ProviderUnavailable, LocalAI
from .behavior_settings import behavior_revision
from .formatting import canonical_reply, display_name
from .conversation import REACTIONS, engagement_action
from .native_agent import MAX_CONTEXT_MESSAGES, retained_from_older_build
from .media import IMAGE_QUESTION, has_visual_content, load_message_images
from .chat_policy import chat_policy
from .reply_followup import direct_reference, routing_decision, message_id
from .state import STALE_REPLY_CONTEXT, StateError
from .evidence_continuity import parent_evidence
from .resource_limits import MEMBER_CACHE_ENTRIES, MEMBER_CACHE_SECONDS, DIAGNOSTIC_ENTRIES, SENT_ID_CANDIDATES

_UNOBSERVED=object()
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
    if not isinstance(error,ProviderError) or isinstance(error,ProviderUnavailable):
        return 'queued',provider_diagnostic(error,GENERATION_LEAD,'; retry scheduled')
    count=1+next((count for count in range(1,REPEATED_FAILURE_LIMIT) if previous==provider_diagnostic(error,GENERATION_LEAD,tail(count))),0)
    if count>=REPEATED_FAILURE_LIMIT:
        return 'rejected',provider_diagnostic(error,'Not retried after the same failure repeated',
                                              f'; held after {REPEATED_FAILURE_LIMIT} identical attempts')
    return 'queued',provider_diagnostic(error,GENERATION_LEAD,tail(count))


def timestamp(value):
    if not isinstance(value,str) or len(value)>40:
        raise ValueError('Invalid timestamp')
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    if result.tzinfo is None:
        raise ValueError('Missing timezone')
    return result.astimezone(timezone.utc)


def utc(value=None):
    return (value or datetime.now(timezone.utc)).isoformat(timespec='milliseconds').replace('+00:00','Z')


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.suppressed=0
        self.preserve_whitespace=False
        self.pre_depth=0
        self.after_break=False
        self.anchors=[]

    def handle_starttag(self,tag,attrs):
        if tag=='a':
            href=dict(attrs).get('href') or ''
            try:
                parsed=urlsplit(href)
                safe=(not self.suppressed and parsed.scheme in ('http','https') and bool(parsed.hostname)
                      and not parsed.username and not parsed.password and len(href)<=2048)
            except ValueError:safe=False
            self.anchors.append((len(self.parts),href if safe else ''))
        if tag=='pre':
            self.preserve_whitespace=True
            self.pre_depth+=1
            self.after_break=False
        if tag in ('script','style'):
            self.suppressed+=1
        if tag in ('p','div','br','li'):
            self.parts.append('\n')
        if tag=='br':self.after_break=not self.pre_depth

    def handle_endtag(self,tag):
        if tag=='a' and self.anchors:
            start,href=self.anchors.pop()
            if href and href not in ''.join(self.parts[start:]):self.parts.append(' ('+href+')')
        if tag=='pre':self.pre_depth=max(0,self.pre_depth-1)
        if tag in ('script','style') and self.suppressed:
            self.suppressed-=1

    def handle_data(self,data):
        if not self.suppressed:
            if self.after_break:
                # Graph pretty-prints each br with a source newline; it is not
                # another rendered line break. Literal pre content is untouched.
                if data.startswith('\r\n'):data=data[2:]
                elif data.startswith('\n'):data=data[1:]
                self.after_break=False
            self.parts.append(data)


def text_body(message):
    body=message.get('body',{})
    content=body.get('content','') if isinstance(body,dict) else ''
    if not isinstance(content,str) or len(content)>32768:
        return ''
    if body.get('contentType')=='html':
        parser=_Text();parser.feed(content);content=''.join(parser.parts)
        if parser.preserve_whitespace:return content[:6000]
    return re.sub(r'[ \t]+',' ',content).strip()[:6000]


def mentioned(message,user_id):
    if not isinstance(message.get('mentions',[]),list):return False
    return any(isinstance(m,dict) and isinstance(m.get('mentioned'),dict)
               and isinstance(m['mentioned'].get('user'),dict)
               and m['mentioned']['user'].get('id')==user_id
               for m in message.get('mentions',[]))


def source_revision(message):
    """Content revision only: reactions update lastModifiedDateTime, not content."""
    value={name:message.get(name) for name in ('id','from','body','attachments','mentions',
        'lastEditedDateTime','deletedDateTime','messageType')}
    if message.get('replyToId') is not None:value['replyToId']=message['replyToId']
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def source_content_matches(row,message):
    if (not isinstance(message,dict) or message.get('id')!=row['source_id']
            or ((message.get('from') or {}).get('user') or {}).get('id')!=row['sender']
            or message.get('deletedDateTime') or message.get('messageType','message')!='message'):
        return False
    content=text_body(message) or (IMAGE_QUESTION if has_visual_content(message) else '')
    if row['question']==WITHHELD:return blocks_request(content)
    return content==row['question']


def progress_eligible(question,verdict,auto=True):
    """A progress note only for work the classifier found (never banter, privacy refusals or credential requests)."""
    return bool(auto and verdict.get('project_related') is True and not blocks_request(question)
                and verdict.get('sensitive') is not True and verdict.get('banter') is not True)


def natural_acknowledgement(question,suggestion,recent,config):
    """The classifier's own short progress note, used once per conversation; only shape and secrets are checked."""
    def key(text):return re.sub(r'\W+',' ',text.casefold()).strip()
    if not isinstance(suggestion,str):return None
    text=canonical_reply(suggestion)
    if (not text or len(text)>240 or '\n' in text or key(text) in {key(item) for item in recent}
            or contains_sensitive_material(text)):return None
    return text


def provider_diagnostic(error,lead,tail=''):
    """ProviderError text is fixed and non-secret by design; any other failure stays generic."""
    if not isinstance(error,ProviderError) or isinstance(error,SensitiveOutput):return lead+tail
    return f'{lead} ({str(error)[:max(0,197-len(lead)-len(tail))]}){tail}'


class Assistant:
    def __init__(self,config,graph,knowledge,ai,store,clock=time.time,wait_for=None):
        self.config=config;self.graph=graph;self.knowledge=knowledge;self.ai=ai;self.store=store;self.clock=clock
        self.user=None;self.errors=OrderedDict();self.member_cache=OrderedDict()
        self.auto_send=config.get('send_mode','auto')=='auto'
        self.membership=MembershipPolicy(config)
        self.wait_for=wait_for or (lambda future,seconds:future.result(timeout=seconds))
        self.behavior=reply_behavior(config)
        self.account_name=self.behavior['display_name']
        self.authenticated_name=''
        self.applied_behavior_revision=behavior_revision(config)
        self.before_message=self.learning=None   # learning: lessons.LessonLearner, live worker only
        self.session_started=utc(datetime.fromtimestamp(self.clock(),timezone.utc))
        self.channel_discovery=None
        self._channel_discovery_error=False
        self._automatic_channel_ids=set()
        self._automatic_channel_starts={}

    def approved_channels(self,force=False):
        """Combine owner-configured channels with freshly verified work sources."""
        manual=list(self.config.get('channels',[]))
        automatic=[]
        enabled=self.behavior.get('discover_channels',False) and self.behavior['channel_mentions']
        if enabled or self.channel_discovery is not None:
            try:
                if self.channel_discovery is None:
                    from .channels import ChannelDiscovery
                    self.channel_discovery=ChannelDiscovery(self.config,self.graph,self.membership,clock=self.clock)
                automatic=self.channel_discovery.refresh(enabled=enabled,force=force)
                self._channel_discovery_error=False
                self.errors.pop('channel_discovery',None)
            except (ApiError,OSError,ValueError,TypeError):
                self._channel_discovery_error=True
                self._error('channel_discovery','Automatic channel discovery unavailable')
        manual_ids={(item['team_id'],item['channel_id']) for item in manual}
        self._automatic_channel_ids={(item['team_id'],item['channel_id']) for item in automatic}-manual_ids
        first_seen=utc(datetime.fromtimestamp(max(self.clock(),timestamp(self.session_started).timestamp()),timezone.utc))
        previous=self._automatic_channel_starts
        self._automatic_channel_starts={
            identity:(previous[identity] if identity in previous else
                self.store.monitoring_start('channel:'+identity[0]+':'+identity[1],first_seen))
            for identity in self._automatic_channel_ids}
        combined={(item['team_id'],item['channel_id']):item for item in automatic}
        combined.update({(item['team_id'],item['channel_id']):item for item in manual})
        return list(combined.values())

    def channel_status(self):
        if self._channel_discovery_error:return {'state':'unavailable','reason':'discovery_failed'}
        if self.channel_discovery is not None:return self.channel_discovery.status()
        return {'state':'pending' if self.behavior.get('discover_channels',False) and self.behavior['channel_mentions'] else 'disabled',
                'configured_channels':len(self.config.get('channels',[]))}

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

    def _trusted_members(self,chat_id,refresh=False):
        now=self.clock()
        for identity in list(self.member_cache):
            if self.member_cache[identity][0]<=now:self.member_cache.pop(identity,None)
        cached=self.member_cache.get(chat_id)
        if not refresh and cached and cached[0]>now:
            self.member_cache.move_to_end(chat_id)
            return cached[1]
        values=self.graph.members(chat_id)
        # Every participant must belong to home or an explicitly trusted work tenant.
        allowed=set()
        for member in values:
            if not self.membership.allows(member):
                self._cache_members(chat_id,set())
                return set()
            allowed.add(member['userId'])
        if self.user not in allowed:
            allowed=set()
        self._cache_members(chat_id,allowed)
        return allowed

    def _cache_members(self,chat_id,allowed):
        self.member_cache.pop(chat_id,None)
        self.member_cache[chat_id]=(self.clock()+MEMBER_CACHE_SECONDS,allowed)
        while len(self.member_cache)>MEMBER_CACHE_ENTRIES:self.member_cache.popitem(last=False)

    def _error(self,key,message):
        self.errors.pop(key,None)
        self.errors[key]=message
        while len(self.errors)>DIAGNOSTIC_ENTRIES:self.errors.popitem(last=False)

    def _trusted_channel_members(self,team_id,channel_id):
        allowed=set()
        for member in self.graph.channel_members(team_id,channel_id):
            if not self.membership.allows(member):
                return set()
            allowed.add(member['userId'])
        return allowed if self.user in allowed else set()

    def _current_members(self,destination):
        if destination['kind']=='chat':
            return self._trusted_members(destination['chat_id'],refresh=True)
        configured=next((set(item.get('allowed_users',[])) for item in self.approved_channels()
            if item['team_id']==destination['team_id'] and item['channel_id']==destination['channel_id']),set())
        trusted=self._trusted_channel_members(destination['team_id'],destination['channel_id'])
        return (trusted & configured) | ({self.user} if trusted and configured else set())

    def _addressing(self,message,destination,require_mention,allowed):
        """The same receipt/member/parent proof at intake, inference and outbound checks."""
        kind='channel' if destination['kind']=='channel' else ('group' if require_mention else 'oneOnOne')
        sender=((message.get('from') or {}).get('user') or {}).get('id')
        reference=direct_reference(message,kind)
        facts={'kind':kind,'scope_enabled':self.behavior['channel_mentions' if kind=='channel' else
                    'group_mentions' if require_mention else 'direct_messages'],
            'source_valid':bool(message_id(message.get('id')) and sender!=self.user
                and message.get('messageType','message')=='message' and not message.get('deletedDateTime')
                and not (message.get('from') or {}).get('application')),
            'sender_enabled':not self.config.get('allowed_users') or sender in self.config['allowed_users'],
            'sender_current_member':sender in allowed,'owner_current_member':self.user in allowed,
            'owner_mention':mentioned(message,self.user),'reference':reference['reference'],
            'reference_unambiguous':reference['unambiguous'],'correlation':'none','same_destination':False,
            'parent_fresh_accessible':False,'parent_owner_authored':False,
            'parent_normal_nondeleted':False,'parent_precedes_source':False}
        parent=None;receipt=None
        # A real mention independently addresses the assistant. No quote preview is authority.
        if reference['id'] and all(facts[key] for key in (
                'scope_enabled','source_valid','sender_enabled','sender_current_member','owner_current_member')):
            conversation=('chat:'+destination['chat_id'] if kind!='channel' else
                          'channel:'+destination['team_id']+':'+destination['channel_id'])
            receipt=self.store.sent_response_record(conversation,destination,reference['id'])
            correlation=receipt['correlation'] if receipt else None
            if correlation:
                current=self._current_members(destination)
                facts['sender_current_member']=sender in current
                facts['owner_current_member']=self.user in current
                getter='get_chat_message' if kind!='channel' else 'get_channel_message'
                if facts['sender_current_member'] and facts['owner_current_member'] and callable(getattr(self.graph,getter,None)):
                    try:parent=self._message(destination,reference['id'])
                    except ApiError as error:
                        if error.status not in (403,404,410):raise
                    if isinstance(parent,dict):
                        facts['correlation']=correlation
                        facts['same_destination']=True  # The receipt and fixed Graph path both use this destination.
                        facts['parent_fresh_accessible']=parent.get('id')==reference['id'] and parent.get('id')!=message.get('id')
                        facts['parent_owner_authored']=((parent.get('from') or {}).get('user') or {}).get('id')==self.user
                        facts['parent_normal_nondeleted']=bool(parent.get('messageType','message')=='message'
                            and not parent.get('deletedDateTime') and not (parent.get('from') or {}).get('application'))
                        try:facts['parent_precedes_source']=timestamp(parent.get('createdDateTime'))<timestamp(message.get('createdDateTime'))
                        except (ValueError,TypeError):pass
        decision=routing_decision(facts)
        related=routing_decision({**facts,'owner_mention':False})['route']=='bot_reply'
        matched=bool(receipt and receipt.get('correlation'))
        continuity=parent_evidence(matched=matched,fresh=related,
            ambiguous=not reference['unambiguous'] or bool(receipt and receipt.get('ambiguous')))
        return {**decision,'parent':parent if related else None,'reference':reference,
                'parent_key':receipt['source_key'] if matched else None,
                'parent_known':continuity!='unknown'}

    def _record(self,message,destination,require_mention,allowed):
        scope='channel_mentions' if destination.get('kind')=='channel' else ('group_mentions' if require_mention else 'direct_messages')
        if not self.behavior[scope]:return None
        if not isinstance(message,dict) or message.get('messageType','message')!='message' or message.get('deletedDateTime'):
            return None
        sender=(message.get('from') or {}).get('user') or {}
        user=sender.get('id')
        if not isinstance(user,str) or user==self.user or user not in allowed:
            return None
        addressing=self._addressing(message,destination,require_mention,allowed)
        if addressing['route']=='denied':
            return None
        if self.config.get('allowed_users') and user not in self.config['allowed_users']:
            return None
        content=text_body(message)
        if not content and has_visual_content(message):content=IMAGE_QUESTION
        if blocks_request(content):content=WITHHELD
        try:
            created=timestamp(message.get('createdDateTime'))
            if created<=timestamp(self.store.get_meta('started')) or created.timestamp()>self.clock()+300:
                return None
        except (ValueError,TypeError):
            return None
        if not content or not isinstance(message.get('id'),str) or len(message['id'])>500:
            return None
        return {'id':message['id'],'sender':user,'sender_name':display_name(sender.get('displayName')),
                'question':content,'created':utc(created),'destination':destination,
                'source_revision':source_revision(message),'parent_key':addressing['parent_key'],
                'parent_known':addressing['parent_known']}

    def poll_chats(self):
        self._scan_chats(self.graph.chats())

    def resync_chat(self,chat_id):
        self._scan_chats([self.graph.get_chat(chat_id)])

    def _scan_chats(self,chats):
        for chat in chats:
            chat_id=chat.get('id');kind=chat.get('chatType')
            policy=chat_policy(kind)
            if not isinstance(chat_id,str) or policy is None:
                continue
            if not self.behavior[policy['setting']]:continue
            conversation='chat:'+chat_id
            try:
                started=datetime.fromtimestamp(self.clock(),timezone.utc)
                known_cursor=self.store.cursor(conversation,default='')
                allowed=self._trusted_members(chat_id)
                if not allowed:continue
                bootstrap=(self.store.monitoring_start(conversation,self.session_started)
                           if kind=='meeting' and not known_cursor else self.store.monitoring_start(conversation))
                boundary=known_cursor or bootstrap or self.store.get_meta('started')
                since=utc(timestamp(boundary)-timedelta(seconds=120))
                messages=self.graph.messages(chat_id,since=since)
                records=[]
                for message in messages:
                    if bootstrap:
                        try:
                            if timestamp(message.get('createdDateTime'))<timestamp(bootstrap):continue
                        except (ValueError,TypeError):continue
                    record=self._record(message,{'kind':'chat','chat_id':chat_id},policy['requires_mention'],allowed)
                    if record:records.append(record)
                self.store.ingest(conversation,utc(started),records)
                self.errors.pop(conversation,None)
            except (ApiError,ValueError,TypeError):
                self._error(conversation,'Chat scan unavailable; scan boundary retained')

    def poll_channels(self):
        self._scan_channels(self.approved_channels())

    def resync_channel(self,team_id,channel_id):
        channels=[c for c in self.approved_channels() if c['team_id']==team_id and c['channel_id']==channel_id]
        if not channels:raise ValueError('Unconfigured channel')
        self._scan_channels(channels)

    def _scan_channels(self,channels):
        if not self.behavior['channel_mentions']:return
        for channel in channels:
            team_id,channel_id=channel['team_id'],channel['channel_id']
            conversation='channel:'+team_id+':'+channel_id
            # Configured channels only; every participant must be a trusted work identity.
            try:
                started=datetime.fromtimestamp(self.clock(),timezone.utc)
                configured=set(channel.get('allowed_users',[]))
                if not configured:
                    self._error(conversation,'Channel requires configured trusted participant IDs')
                    continue
                trusted=self._trusted_channel_members(team_id,channel_id)
                allowed=trusted & configured
                if not allowed:
                    self._error(conversation,'Channel membership no longer permitted')
                    continue
                allowed.add(self.user)
                known_cursor=self.store.cursor(conversation,default='')
                bootstrap=(self.store.monitoring_start(conversation,
                               self._automatic_channel_starts.get((team_id,channel_id),utc(started)))
                           if not known_cursor else self.store.monitoring_start(conversation))
                boundary=known_cursor or bootstrap
                since=utc(timestamp(boundary)-timedelta(seconds=120))
                window=callable(getattr(self.graph,'channel_window',None))
                roots=(self.graph.channel_window(team_id,channel_id,since) if window else self.graph.channel_messages(team_id,channel_id))
                records=[]
                if not isinstance(roots,list):raise ApiError('Channel recovery window unavailable')
                if not window and len(roots)>100:
                    raise ApiError('Channel exceeds bounded thread scan; configure a narrower source')
                for root in roots:
                    if not isinstance(root,dict):raise ApiError('Channel recovery window unavailable')
                    parent=root.get('id')
                    if not isinstance(parent,str):continue
                    destination={'kind':'channel','team_id':team_id,'channel_id':channel_id,'parent_id':parent}
                    replies=root.get('replies',[]) if window else self.graph.channel_replies(team_id,channel_id,parent)
                    if not isinstance(replies,list):raise ApiError('Channel replies unavailable')
                    for message in [root,*replies]:
                        if bootstrap:
                            try:
                                if timestamp(message.get('createdDateTime'))<timestamp(bootstrap):continue
                            except (ValueError,TypeError):continue
                        record=self._record(message,destination,True,allowed)
                        if record:records.append(record)
                self.store.ingest(conversation,utc(started),records)
                self.errors.pop(conversation,None)
            except (ApiError,ValueError,TypeError):
                self._error(conversation,'Channel scan unavailable; scan boundary retained')

    def accept_event(self,destination,message_id):
        """Read one authenticated notification resource; callback data is not authority."""
        if not isinstance(destination,dict) or not isinstance(message_id,str):raise ValueError('Invalid notification destination')
        if destination.get('kind')=='chat' and set(destination)=={'kind','chat_id'}:
            chat_id=destination['chat_id'];chat=self.graph.get_chat(chat_id)
            policy=chat_policy(chat.get('chatType'))
            if chat.get('id')!=chat_id or policy is None:return
            allowed=self._trusted_members(chat_id,refresh=True)
            if not allowed:return
            message=self.graph.get_chat_message(chat_id,message_id)
            require_mention=policy['requires_mention'];conversation='chat:'+chat_id
        elif destination.get('kind')=='channel' and set(destination)=={'kind','team_id','channel_id','parent_id'}:
            team_id,channel_id,parent=destination['team_id'],destination['channel_id'],destination['parent_id']
            channel=next((c for c in self.approved_channels() if c['team_id']==team_id and c['channel_id']==channel_id),None)
            if not channel:return
            trusted=self._trusted_channel_members(team_id,channel_id)
            allowed=(trusted&set(channel.get('allowed_users',[]))) | ({self.user} if trusted else set())
            if not allowed:return
            message=self.graph.get_channel_message(team_id,channel_id,parent,None if message_id==parent else message_id)
            require_mention=True;conversation='channel:'+team_id+':'+channel_id
        else:raise ValueError('Invalid notification destination')
        if message.get('id')!=message_id:raise ValueError('Notification message identity mismatch')
        record=self._record(message,destination,require_mention,allowed)
        if record:self.store.ingest_event(conversation,[record])

    def _recent(self,destination,since=None):
        if destination['kind']=='chat':
            return self.graph.messages(destination['chat_id'],since=since)
        return self.graph.channel_replies(destination['team_id'],destination['channel_id'],destination['parent_id'])

    def _message(self,destination,message_id):
        if destination['kind']=='chat':
            return self.graph.get_chat_message(destination['chat_id'],message_id)
        return self.graph.get_channel_message(destination['team_id'],destination['channel_id'],destination['parent_id'],
            None if message_id==destination['parent_id'] else message_id)

    def _turn_inputs(self,row,destination):
        """Fresh access checks precede all raw-context and media retrieval."""
        getter='get_chat_message' if destination['kind']=='chat' else 'get_channel_message'
        if not callable(getattr(self.graph,getter,None)):
            # Historical injected offline graphs implement only text delivery.
            return (),()
        if self.config.get('allowed_users') and row['sender'] not in self.config['allowed_users']:
            self.store.update(row['key'],'rejected',last_error='Sender no longer enabled');return (),()
        if destination['kind']=='channel' and not self.behavior['channel_mentions']:
            self.store.update(row['key'],'ignored',last_error='Channel replies disabled');return (),()
        require_mention=destination['kind']=='channel'
        if destination['kind']=='chat':
            chat=self.graph.get_chat(destination['chat_id'])
            policy=chat_policy(chat.get('chatType')) if isinstance(chat,dict) else None
            if policy is None or chat.get('id')!=destination['chat_id']:
                raise ApiError('Conversation type unavailable')
            if not self.behavior[policy['setting']]:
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
        original_text=text_body(original) or (IMAGE_QUESTION if has_visual_content(original) else '')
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
            for item in ([parent] if parent else [])+recent:
                if not isinstance(item,dict):continue
                identity=item.get('id') if isinstance(item,dict) else None
                if identity in seen:continue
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
                if require_mention:turn['speaker']=display_name(((item.get('from') or {}).get('user') or {}).get('displayName')) or 'Work participant'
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
        self.store.source_guard(row['key'],snapshots)
        selected=context[-MAX_CONTEXT_MESSAGES:]
        explicit=next((item for item in context if item.get('reply_parent')),None)
        if explicit is not None and explicit not in selected:selected=[explicit,*selected[-(MAX_CONTEXT_MESSAGES-1):]]
        return images,tuple(selected)

    def _stale_source(self,row,reason,snapshots,*,retry=False):
        if any(item['id']!=row['source_id'] for item in snapshots or ()):
            # Re-observation must not erase parent evidence and revive an old
            # native completion under a same-text, different-context request.
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT)
        else:
            values={'next_attempt':self.clock()+60} if retry else {}
            self.store.update(row['key'],'ignored',last_error=reason,**values)
        return False

    def _fresh_source(self,row,destination,*,original=_UNOBSERVED):
        """Do not send an answer to content changed while inference was running."""
        getter='get_chat_message' if destination['kind']=='chat' else 'get_channel_message'
        if not callable(getattr(self.graph,getter,None)):return True
        if original is _UNOBSERVED:
            try:original=self._message(destination,row['source_id'])
            except ApiError as error:
                if error.status not in (403,404,410):raise
                self.store.update(row['key'],'ignored',last_error='Original message is no longer accessible')
                return False
        snapshots=self.store.source_guard(row['key'])
        # A retained privacy refusal may have a withheld question. Its original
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
            policy=chat_policy(chat.get('chatType')) if isinstance(chat,dict) else None
            if (not isinstance(chat,dict) or chat.get('id')!=destination['chat_id']
                    or policy is None):
                raise ApiError('Conversation type unavailable; reply withheld')
            require_mention=policy['requires_mention']
        addressing=self._addressing(original,destination,require_mention,self._current_members(destination))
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
        if snapshots is None and row.get('_fixed_reply'):
            snapshots=[{'id':original['id'],'revision':source_revision(original)}]
            if addressing['parent'] is not None:
                snapshots.append({'id':addressing['parent']['id'],'revision':source_revision(addressing['parent'])})
            self.store.source_guard(row['key'],snapshots)
        if (row['_explicit_reply'] and row.get('action')!='react'
                and not any(item['id']==addressing['parent']['id'] for item in snapshots or ())):
            self.store.update(row['key'],'rejected',last_error=STALE_REPLY_CONTEXT);return False
        if snapshots is None and has_visual_content(original) and original.get('lastEditedDateTime'):
            self.store.update(row['key'],'ignored',next_attempt=self.clock()+60,last_error='Source changed before delivery');return False
        for snapshot in snapshots or ():
            try:
                current=(original if snapshot['id']==row['source_id'] else
                         addressing['parent'] if addressing['parent'] is not None and snapshot['id']==addressing['parent']['id'] else
                         self._message(destination,snapshot['id']))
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
            if destination['kind']=='chat':allowed=self._trusted_members(destination['chat_id'],refresh=True)
            else:allowed=self._trusted_channel_members(destination['team_id'],destination['channel_id'])
            if row['sender'] not in allowed:
                self.store.update(row['key'],'rejected',last_error='Reaction membership no longer permitted');return
            original=self._message(destination,row['source_id'])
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
        for message in self._recent(destination,since=since):
            sender=(message.get('from') or {}).get('user') or {}
            try:
                created=timestamp(message.get('createdDateTime')).timestamp()
            except (ValueError,TypeError):continue
            if sender.get('id')==self.user and text_body(message)==row['reply'] and abs(created-(row['sending_at'] or 0))<=600:
                matches.append(message)
        if len(matches)==1:
            self.store.update(row['key'],'sent',response_id=matches[0].get('id'),last_error=None)
        else:
            self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,last_error='Delivery outcome still unknown; automatic resend withheld')

    def _can_send(self,row,destination):
        if self.config.get('allowed_users') and row['sender'] not in self.config['allowed_users']:
            self.store.update(row['key'],'rejected',last_error='Sender no longer enabled');return False
        if not self.behavior['general_chat']:
            saved=self.store.get(row['key'])
            route=saved.get('reply_route') if saved else None
            if route=='general':
                self.store.update(row['key'],'ignored',last_error='General chat disabled in reply settings')
                return False
            if route not in ('project','blocked'):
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
            policy=chat_policy(chat.get('chatType')) if isinstance(chat,dict) else None
            if (not isinstance(chat,dict) or chat.get('id')!=destination['chat_id']
                    or policy is None):
                raise ApiError('Conversation type unavailable; reply withheld')
            permitted=self.behavior[policy['setting']]
        if not permitted:
            self.store.update(row['key'],'ignored',last_error='Replies disabled for this conversation type')
            return False
        if destination['kind']=='channel':
            channel=next((item for item in self.approved_channels()
                if item['team_id']==destination['team_id'] and item['channel_id']==destination['channel_id']),None)
            if channel is None or row['sender'] not in set(channel.get('allowed_users',[])):
                self.store.update(row['key'],'rejected',last_error='Channel recipient no longer configured');return False
        if destination['kind']=='chat' and row['sender'] not in self._trusted_members(destination['chat_id'],refresh=True):
            self.store.update(row['key'],'rejected',last_error='Recipient membership no longer permitted')
            return False
        if destination['kind']=='channel' and row['sender'] not in self._trusted_channel_members(destination['team_id'],destination['channel_id']):
            self.store.update(row['key'],'rejected',last_error='Channel membership no longer permitted')
            return False
        if self.config.get('pause_on_manual_reply',True):
            recent=self._recent(destination,since=row['created'])
            candidates=list({message['id'] for message in recent
                if isinstance(message.get('id'),str) and message['id']
                and ((message.get('from') or {}).get('user') or {}).get('id')==self.user})
            automated=set()
            for offset in range(0,len(candidates),SENT_ID_CANDIDATES):
                automated.update(self.store.sent_ids(row['conversation'],destination=destination,
                    candidate_ids=candidates[offset:offset+SENT_ID_CANDIDATES]))
            for message in recent:
                sender=(message.get('from') or {}).get('user') or {}
                try:
                    after_source=timestamp(message.get('createdDateTime'))>timestamp(row['created'])
                except (ValueError,TypeError):continue
                if sender.get('id')==self.user and message.get('id') not in automated and after_source:
                    self.store.update(row['key'],'ignored',last_error='You already replied in this conversation')
                    if self.learning is not None:self.learning.capture_owner_reply(row,destination,recent,message)
                    return False
        if not self._fresh_source(row,destination):return False
        directory=getattr(self.knowledge,'action_state',None)
        if directory is not None and row.get('reply')!=REFUSAL:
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

    def _settle_progress(self,row,destination):
        progress=self.store.progress_get(row['key'])
        if not progress:return True
        if progress['state']=='prepared':
            self.store.progress_update(row['key'],'cancelled')
            return True
        if progress['state'] not in ('sending','uncertain'):return True
        # A common acknowledgement is not a correlation identifier. An exact
        # self-authored match may be the owner's manual reply or an older ack.
        # Graph supplies no supported send-attempt identity after an unknown
        # POST result, so text/time cannot safely turn uncertainty into success.
        self.store.progress_update(row['key'],'uncertain',next_attempt=self.clock()+120,
            last_error='Progress delivery outcome unknown; final held and no automatic resend')
        return False

    def _send_progress(self,row,destination,ready,suggestion=None):
        if not self.auto_send or not self.behavior['acknowledgement'] or ready() or self.store.progress_get(row['key']):return
        text=(self.behavior['acknowledgement_text'] if self.behavior['acknowledgement_mode']=='fixed' else
              natural_acknowledgement(row['question'],suggestion,self.store.recent_progress(row['conversation']),self.config))
        if not text:return
        progress=self.store.progress_prepare(row,text)
        try:
            if not self._can_send(row,destination):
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
        for item in messages:
            if not isinstance(item,dict) or item.get('id')==row['source_id']:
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

    def _review_outgoing_reply(self,row,saved):
        """Inspect retained drafts without repeating the native job or altering uncertain-send evidence."""
        refresh_known_secrets()
        reply=saved.get('reply') or row.get('reply') or ''
        reviewed=False
        history=self.store.history(row['conversation'],row['sender'],turns=self.behavior['memory_turns'],exclude_key=row['key'])
        context=self._outgoing_privacy_context(row)
        digest=reply_privacy_digest(row['question'],reply,history,context)
        protected=contains_sensitive_material(reply)
        reviewer=getattr(self.ai,'review_reply_privacy',None)
        if not protected and reply!=REFUSAL and saved.get('privacy_digest')!=digest and callable(reviewer):
            safe=reviewer(row['question'],reply,history,context=context)
            reviewed=True
            if not safe:
                if blocks_request(row['question']):
                    protected=True
                else:
                    repaired=self._repair_outgoing_privacy(row,reply,history,context,digest,reviewer)
                    if repaired is None:
                        # A semantic veto is not evidence that an ordinary work
                        # request asked for credentials. Preserve the native work
                        # and unsent draft for its owner, without a generic accusation.
                        self.store.update(row['key'],'draft',reply=reply,reply_route='blocked',privacy_digest=None,
                            last_error='Reply needs owner review after its privacy check; no message sent')
                        row.update(reply=reply,state='draft',reply_route='blocked')
                        return reviewed
                    reply=repaired
                    digest=reply_privacy_digest(row['question'],reply,history,context)
        if protected:
            reply=REFUSAL
            digest=reply_privacy_digest(row['question'],reply,history,context)
            self.store.update(row['key'],'prepared',reply=reply,reply_route='blocked',privacy_digest=digest,
                              last_error='Protected reply text withheld')
            row['reply_route']='blocked'
        elif reviewed:
            self.store.update(row['key'],'prepared',reply=reply,privacy_digest=digest)
        row['reply']=reply
        return reviewed

    def _repair_outgoing_privacy(self,row,reply,history,context,digest,reviewer):
        """Spend at most one durable tool-free repair for this retained message."""
        repairer=getattr(self.ai,'repair_reply_privacy',None)
        if not callable(repairer):return None
        refresh_known_secrets()
        if contains_sensitive_material(reply):return None
        marker=json.dumps({'version':REPLY_PRIVACY_VERSION,'input_digest':digest,'attempts':1},sort_keys=True)
        with self.store.db:
            cursor=self.store.db.execute('INSERT OR IGNORE INTO metadata(key,value) VALUES (?,?)',
                                        ('reply-privacy-repair:'+row['key'],marker))
        if cursor.rowcount!=1:return None
        try:
            repaired=repairer(row['question'],reply,history,context=context)
            refresh_known_secrets()
            if (not isinstance(repaired,str) or not repaired.strip() or len(repaired)>4000 or '\0' in repaired
                    or repaired.strip()==REFUSAL or contains_sensitive_material(repaired)):
                return None
            repaired=repaired.strip()
            if not reviewer(row['question'],repaired,history,context=context,original_reply=reply):return None
            return repaired
        except (ProviderError,ValueError,TypeError):
            return None

    def _send(self,row,destination):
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
        if saved and saved.get('action')=='react':
            try:
                if self._can_send(row,destination):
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
                    self._send_reaction(saved,destination)
            except ApiError as error:self._reaction_failure(saved,error)
            return
        if not self._can_send(row,destination):return
        reviewed=self._review_outgoing_reply(row,saved or row)
        if self.store.get(row['key'])['state']=='draft':return
        if reviewed and not self._can_send(row,destination):return
        # Fresh final gate also covers rotation during contextual review or membership/source checks.
        refresh_known_secrets()
        if contains_sensitive_material(row['reply']):
            self.store.update(row['key'],'prepared',reply=REFUSAL,reply_route='blocked',privacy_digest=None,
                              last_error='Protected reply text withheld')
            row['reply']=REFUSAL
            row['reply_route']='blocked'
            if contains_sensitive_material(REFUSAL):
                raise ProviderError('Safe reply unavailable under the current privacy registry.')
        self.store.update(row['key'],'sending',sending_at=self.clock())
        try:
            if destination['kind']=='chat':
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

    def _send_reaction(self,row,destination):
        reaction=row.get('reaction')
        if reaction not in REACTIONS:raise ValueError('Invalid retained reaction')
        if not self.behavior['reactions'] or not self.behavior['selective_replies']:
            self.store.update(row['key'],'ignored',last_error='Reactions disabled in reply settings');return
        original=self._message(destination,row['source_id'])
        if not self._fresh_source(row,destination,original=original):return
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

    def _reply(self,row):
        """(reply, private, provider): one path, the brain (local AI CLI) answers every message with full context."""
        self.store.update(row['key'],'generating',action='reply',reaction='')
        if blocks_request(row['question']):
            row['_fixed_reply']=True
            self.store.update(row['key'],'generating',reply_route='blocked')
            return REFUSAL,True,row.get('provider')
        history=self.store.history(row['conversation'],row['sender'],turns=self.behavior['memory_turns'],exclude_key=row['key'])
        images,context=self._turn_inputs(row,json.loads(row['destination']))
        row['_privacy_context']=context
        if self.store.get(row['key'])['state'] in ('ignored','rejected'):return None,False,row.get('provider')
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
            return self._answer(row,history,{'project_related':True},provider,images=images,context=context)
        provider=self.ai.pin(row.get('provider'))
        self.store.update(row['key'],'generating',provider=provider)
        inputs={}
        if images:inputs['images']=images
        if context:inputs['context']=context
        if self.behavior.get('conversation_learning',True) and callable(getattr(self.store,'learned_context',None)):
            learned=self.store.learned_context(row['conversation'],row['sender'],row['question'],
                exclude_key=row['key'],exclude_history=history)
            if learned:inputs['learned_context']=learned
            if callable(getattr(self.store,'native_project_context',None)):
                project_context=self.store.native_project_context(row['conversation'],row['sender'],row['question'],exclude_key=row['key'])
                if project_context:inputs['project_context']=project_context
        lessons=self.learning.for_reply(row) if self.learning is not None else []   # Answer generation only, never classify.
        try:
            # The model's own first read: engagement, sensitivity and whether the message needs work.
            verdict=self.ai.classify(row['question'],history,**inputs)
            if self._produced_by(provider)!=provider:
                provider=self._produced_by(provider)
                self.store.update(row['key'],'generating',provider=provider)
            if verdict.get('sensitive') is True:
                self.store.update(row['key'],'generating',reply_route='blocked')
                return REFUSAL,True,provider
            self.store.update(row['key'],'generating',reply_route='project' if verdict.get('project_related') is True else 'general')
            if verdict.get('project_related') is not True and not self.behavior['general_chat']:
                return None,False,provider
            engagement=engagement_action(verdict,self.behavior,
                                         explicit_mention=row.get('_explicit_mention',False),explicit_reply=row.get('_explicit_reply',False))
            if engagement['action']=='ignore':
                self.store.update(row['key'],'ignored',last_error='Conversation does not need an automatic reply')
                return None,False,provider
            if engagement['action']=='react':
                self.store.update(row['key'],'generating',action='react',reaction=engagement['reaction'])
                return engagement['reaction'],False,provider
        except SensitiveOutput:
            self.store.update(row['key'],'generating',reply_route='blocked')
            return REFUSAL,True,provider
        if not progress_eligible(row['question'],verdict,self.auto_send and self.behavior['acknowledgement']):return self._answer(row,history,verdict,provider,reply_lessons=lessons,**inputs)
        delay=self.behavior['acknowledgement_delay']
        if isinstance(delay,bool) or not isinstance(delay,(int,float)) or not 0<=delay<=60:raise ValueError('Invalid progress delay')
        destination=json.loads(row['destination'])
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='teams-answer') as executor:
            future=executor.submit(self._answer,row,history,verdict,provider,reply_lessons=lessons,**inputs)
            try:return self.wait_for(future,delay)
            except TimeoutError:
                if not future.done():self._send_progress(row,destination,future.done,verdict.get('acknowledgement'))
                return future.result()

    def _produced_by(self,provider):
        """The provider that actually produced the inference, after any automatic failover."""
        selected=getattr(self.ai,'selected_provider',None) if isinstance(self.ai,LocalAI) else None
        return selected if selected in ('codex','claude') else provider

    def _answer(self,row,history,verdict,provider,*,images=(),context=(),learned_context=(),project_context=(),reply_lessons=()):
        """The brain's reply: no SQLite or Graph operations on this thread. Only secrets stop what it wrote."""
        try:
            if row.get('_native_cached_result') is not None:
                answer,sources,metadata=row['_native_cached_result']
                if callable(getattr(self.ai,'review_native',None)):
                    answer,sources=self.ai.review_native(row['question'],history,answer,sources,metadata)
            else:
                if callable(getattr(self.knowledge,'bind_requester',None)):
                    from .atlassian_actions import teams_message_link
                    self.knowledge.bind_requester(row['key'],row.get('sender_name') or '',teams_message_link(row.get('destination'),row.get('source_id')))
                from .native_agent import native_requester
                inputs={key:value for key,value in (('images',images),('context',context),('learned_context',learned_context),
                                                   ('project_context',project_context),('reply_lessons',reply_lessons)) if value}
                answer,sources=self.ai.investigate(row['question'],self.knowledge,history,**inputs,request_id=row['key'],
                    conversational=verdict.get('needs_execution') is False,
                    browser_required=verdict.get('needs_browser'),
                    needed_accounts=verdict.get('needed_accounts',()),
                    requester=native_requester(row,json.loads(row['destination']),self.user,self.behavior.get('native_owner_user_ids',())))
            provider=self._produced_by(provider)
        except SensitiveOutput:
            return REFUSAL,True,provider
        finally:
            note=getattr(self.ai,'last_native_note',None)
            if isinstance(note,str) and note:
                row['_provider_diagnostic']=note[:200]   # Owner-only: desktop History, never the coworker's reply.
        if not isinstance(answer,dict) or answer.get('decision') not in ('answer','general','clarify','banter','blocked'):
            raise ValueError('Invalid decision')
        body=answer.get('reply','').strip() if isinstance(answer.get('reply'),str) else ''
        if not body or len(body)>4000:
            raise ValueError('Invalid reply')
        body=canonical_reply(body,answer.get('source_ids') or [])
        if not body:raise ValueError('Empty formatted reply')
        if contains_sensitive_material(body):
            return REFUSAL,True,provider   # The outgoing secret / known-token filter applies to every reply.
        return body,False,provider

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
        saved=self.store.get(message_key)
        if (not saved or saved['state']!='sent' or saved.get('reply_route')=='blocked'
                or not self.behavior.get('conversation_learning',True) or not callable(getattr(self.store,'remember_native_lessons',None))):
            return
        try:
            from .native_agent import load_native_completion
            directory=getattr(self.knowledge,'action_state',None)
            if directory is None:return
            completion=load_native_completion(directory,message_key)
            if completion is None:return
            answer,sources,metadata=completion
            self.store.remember_native_lessons(message_key,metadata.get('learning_notes',()),
                source_id=metadata.get('source_id',''))
            self.errors.pop('learning',None)
        except Exception:
            # A learning failure cannot turn an already sent message into a
            # queued delivery or repeat a completed native job.
            self._error('learning','Native conversation lesson could not be retained')

    def process(self,limit=5):
        import json
        for row in self.store.pending(limit):
            destination=json.loads(row['destination'])
            try:
                if self.before_message is not None:self.before_message()
                if row['state']=='uncertain':
                    self.reconcile(row,destination)
                    self._remember_native_learning(row['key'])
                    continue
                if row['state']=='queued':
                    self.store.update(row['key'],'generating',attempts=row['attempts']+1)
                    body,private,provider=self._reply(row)
                    if self.store.get(row['key'])['state'] in ('ignored','rejected'):continue
                    if body is None:
                        self.store.update(row['key'],'ignored',last_error='General chat disabled in reply settings')
                        continue
                    values={'reply':body,'provider':provider,'last_error':row.get('_provider_diagnostic')}
                    if row.get('_reply_route'):values['reply_route']=row['_reply_route']
                    if private:values.update(question=WITHHELD,reply_route='blocked')
                    self.store.update(row['key'],'prepared',**values)
                    row.update(reply=body,state='prepared')
                self._send(row,destination)
                self._remember_native_learning(row['key'])
            except Exception as error:
                # Internal/raw provider/source exceptions never become a Teams reply or console secret.
                saved=self.store.get(row['key'])
                if saved and saved['state'] in ('sending','uncertain'):
                    self.store.update(row['key'],'uncertain',next_attempt=self.clock()+120,last_error='Delivery reconciliation unavailable')
                elif row['state']=='prepared':
                    reason=('Reply privacy check unavailable; retry scheduled'
                            if isinstance(error,(ReplyPrivacyUnavailable,PrivacyRegistryUnavailable)) else 'Reply delivery deferred')
                    self.store.update(row['key'],'prepared',next_attempt=self.clock()+120,last_error=reason)
                elif isinstance(error,NativeWithheld):
                    # A coworker's run that produced no reply he may see: nothing is sent, the owner's History has why.
                    self.store.update(row['key'],'rejected',next_attempt=0,last_error=str(error)[:200])
                elif row.get('_native_cached_result') is not None or row.get('_native_restore_failed'):
                    # N9: a retained native completion that fails restore or final reply validation once is
                    # discarded and run fresh ONCE when its request recorded no owner action; otherwise (or on
                    # the second failure) it is held for the owner, since re-queueing would loop forever.
                    if self._discard_retained_native(row['key']):
                        self.store.update(row['key'],'queued',next_attempt=0,last_error=NATIVE_RETAINED_RERUN)
                    else:
                        self.store.update(row['key'],'rejected',next_attempt=0,last_error=NATIVE_RETAINED_REJECTED)
                else:
                    state,reason=generation_failure(error,row.get('last_error'))
                    self.store.update(row['key'],state,next_attempt=0 if state=='rejected' else self.clock()+min(900,60*(row['attempts']+1)),
                                      last_error=reason)
        if self.learning is not None:self.learning.step()   # After delivery; starts or collects one background pass.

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
