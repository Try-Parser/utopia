"""Intake: which chats and channels are read, who is trusted, and which messages are queued.

The Assistant composes one Intake and keeps its old method names as thin delegates (callers and tests patch
those names). Intake reads config, behavior, user, graph, store and clock THROUGH the Assistant on every use,
because apply_reply_behavior and initialize reassign them; it never keeps a copy.
"""
from datetime import datetime, timedelta, timezone
from collections import OrderedDict
import hashlib
import json

from .graph import ApiError
from .privacy import WITHHELD, blocks_request
from .formatting import display_name, text_body, timestamp, utc
from .media import IMAGE_QUESTION, has_visual_content
from .chat_policy import addressing_scope, chat_policy
from .reply_followup import direct_reference, routing_decision, message_id
from .evidence_continuity import parent_evidence
from .resource_limits import MEMBER_CACHE_ENTRIES, MEMBER_CACHE_SECONDS
from .membership import TrustedMembers
from .engine_rows import PREFIXES as ENGINE_PREFIXES   # Graph ids never carry them (Jarvis N3).


def through_assistant(name):
    """A read-only attribute that always reads the Assistant's current value."""
    return property(lambda self: getattr(self.assistant, name))


def mentioned_users(message):
    """Ids of the people a message @-mentions; Everyone and tag mentions name no specific person."""
    if not isinstance(message.get('mentions',[]),list):return set()
    users=(m['mentioned']['user'] for m in message.get('mentions',[]) if isinstance(m,dict)
           and isinstance(m.get('mentioned'),dict) and isinstance(m['mentioned'].get('user'),dict))
    return {user['id'] for user in users if isinstance(user.get('id'),str)}


def mentioned(message,user_id):
    return user_id in mentioned_users(message)


def source_revision(message):
    """Content revision only: reactions update lastModifiedDateTime, not content."""
    value={name:message.get(name) for name in ('id','from','body','attachments','mentions',
        'lastEditedDateTime','deletedDateTime','messageType')}
    if message.get('replyToId') is not None:value['replyToId']=message['replyToId']
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


class Intake:
    config, behavior, user = through_assistant('config'), through_assistant('behavior'), through_assistant('user')
    graph, store, clock = through_assistant('graph'), through_assistant('store'), through_assistant('clock')
    membership, session_started = through_assistant('membership'), through_assistant('session_started')

    def __init__(self, assistant):
        self.assistant = assistant
        self.member_cache = OrderedDict()
        self.channel_discovery = None
        self._channel_discovery_error = False
        self._automatic_channel_ids = set()
        self._automatic_channel_starts = {}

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
                self.assistant.errors.pop('channel_discovery',None)
            except (ApiError,OSError,ValueError,TypeError):
                self._channel_discovery_error=True
                self.assistant._error('channel_discovery','Automatic channel discovery unavailable')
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

    def trusted_members(self,chat_id,refresh=False):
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
            if (refusal:=self.membership.refusal(member)) is not None:
                allowed=TrustedMembers(refusal=refusal)
                self._cache_members(chat_id,allowed)
                return allowed
            allowed.add(member['userId'])
        allowed=TrustedMembers(allowed) if self.user in allowed else TrustedMembers(refusal='self_missing')
        self._cache_members(chat_id,allowed)
        return allowed

    def _cache_members(self,chat_id,allowed):
        self.member_cache.pop(chat_id,None)
        self.member_cache[chat_id]=(self.clock()+MEMBER_CACHE_SECONDS,allowed)
        while len(self.member_cache)>MEMBER_CACHE_ENTRIES:self.member_cache.popitem(last=False)

    def trusted_channel_members(self,team_id,channel_id):
        allowed=set()
        for member in self.graph.channel_members(team_id,channel_id):
            if not self.membership.allows(member):
                return set()
            allowed.add(member['userId'])
        return allowed if self.user in allowed else set()

    def current_members(self,destination):
        if destination['kind']=='chat':
            return self.trusted_members(destination['chat_id'],refresh=True)
        configured=next((set(item.get('allowed_users',[])) for item in self.approved_channels()
            if item['team_id']==destination['team_id'] and item['channel_id']==destination['channel_id']),set())
        trusted=self.trusted_channel_members(destination['team_id'],destination['channel_id'])
        return (trusted & configured) | ({self.user} if trusted and configured else set())

    def addressing(self,message,destination,require_mention,allowed):
        """The same receipt/member/parent proof at intake, inference and outbound checks."""
        # A watched group chat needs no mention, so it routes like a direct chat (reply_followup 'ordinary').
        kind='channel' if destination['kind']=='channel' else ('group' if require_mention else 'oneOnOne')
        sender=((message.get('from') or {}).get('user') or {}).get('id')
        reference=direct_reference(message,kind)
        facts={'kind':kind,'scope_enabled':self.behavior[addressing_scope(destination,require_mention,self.behavior)],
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
                current=self.current_members(destination)
                facts['sender_current_member']=sender in current
                facts['owner_current_member']=self.user in current
                getter='get_chat_message' if kind!='channel' else 'get_channel_message'
                if facts['sender_current_member'] and facts['owner_current_member'] and callable(getattr(self.graph,getter,None)):
                    try:parent=self.message(destination,reference['id'])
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
        # A watched chat needs no mention, but a message that @-mentions only other people is addressed to them.
        if (kind=='oneOnOne' and destination.get('chat_id') in (self.behavior.get('watched_group_chats') or ())
                and not facts['owner_mention'] and mentioned_users(message)-{self.user}):
            decision={'route':'denied','written_reply':False}
        related=routing_decision({**facts,'owner_mention':False})['route']=='bot_reply'
        matched=bool(receipt and receipt.get('correlation'))
        continuity=parent_evidence(matched=matched,fresh=related,
            ambiguous=not reference['unambiguous'] or bool(receipt and receipt.get('ambiguous')))
        engine=matched and str(receipt.get('source_key') or '').startswith(ENGINE_PREFIXES)   # Own post: no parent scope.
        return {**decision,'parent':parent if related else None,'reference':reference,
                'parent_key':receipt['source_key'] if matched and not engine else None,
                'parent_known':engine or continuity!='unknown'}

    def _record(self,message,destination,require_mention,allowed):
        if not self.behavior[addressing_scope(destination,require_mention,self.behavior)]:return None
        if not isinstance(message,dict) or message.get('messageType','message')!='message' or message.get('deletedDateTime'):
            return None
        sender=(message.get('from') or {}).get('user') or {}
        user=sender.get('id')
        if not isinstance(user,str) or user==self.user or user not in allowed:
            return None
        addressing=self.addressing(message,destination,require_mention,allowed)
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
        if not content or not isinstance(message.get('id'),str) or len(message['id'])>500 or message['id'].startswith(ENGINE_PREFIXES):
            return None
        return {'id':message['id'],'sender':user,'sender_name':display_name(sender.get('displayName')),
                'question':content,'created':utc(created),'destination':destination,
                'source_revision':source_revision(message),'parent_key':addressing['parent_key'],
                'parent_known':addressing['parent_known']}

    def poll_chats(self):
        self.scan_chats(self.graph.chats())

    def resync_chat(self,chat_id):
        self.scan_chats([self.graph.get_chat(chat_id)])

    def scan_chats(self,chats):
        for chat in chats:
            chat_id=chat.get('id');kind=chat.get('chatType')
            policy=chat_policy(kind,chat,self.behavior)
            if not isinstance(chat_id,str) or policy is None:
                continue
            if not self.behavior[policy['setting']]:continue
            conversation='chat:'+chat_id
            try:
                started=datetime.fromtimestamp(self.clock(),timezone.utc)
                known_cursor=self.store.cursor(conversation,default='')
                allowed=self.trusted_members(chat_id)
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
                self.assistant.errors.pop(conversation,None)
            except (ApiError,ValueError,TypeError):
                self.assistant._error(conversation,'Chat scan unavailable; scan boundary retained')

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
                    self.assistant._error(conversation,'Channel requires configured trusted participant IDs')
                    continue
                trusted=self.trusted_channel_members(team_id,channel_id)
                allowed=trusted & configured
                if not allowed:
                    self.assistant._error(conversation,'Channel membership no longer permitted')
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
                self.assistant.errors.pop(conversation,None)
            except (ApiError,ValueError,TypeError):
                self.assistant._error(conversation,'Channel scan unavailable; scan boundary retained')

    def accept_event(self,destination,message_id):
        """Read one authenticated notification resource; callback data is not authority."""
        if not isinstance(destination,dict) or not isinstance(message_id,str):raise ValueError('Invalid notification destination')
        if destination.get('kind')=='chat' and set(destination)=={'kind','chat_id'}:
            chat_id=destination['chat_id'];chat=self.graph.get_chat(chat_id)
            policy=chat_policy(chat.get('chatType'),chat,self.behavior)
            if chat.get('id')!=chat_id or policy is None:return
            allowed=self.trusted_members(chat_id,refresh=True)
            if not allowed:return
            message=self.graph.get_chat_message(chat_id,message_id)
            require_mention=policy['requires_mention'];conversation='chat:'+chat_id
        elif destination.get('kind')=='channel' and set(destination)=={'kind','team_id','channel_id','parent_id'}:
            team_id,channel_id,parent=destination['team_id'],destination['channel_id'],destination['parent_id']
            channel=next((c for c in self.approved_channels() if c['team_id']==team_id and c['channel_id']==channel_id),None)
            if not channel:return
            trusted=self.trusted_channel_members(team_id,channel_id)
            allowed=(trusted&set(channel.get('allowed_users',[]))) | ({self.user} if trusted else set())
            if not allowed:return
            message=self.graph.get_channel_message(team_id,channel_id,parent,None if message_id==parent else message_id)
            require_mention=True;conversation='channel:'+team_id+':'+channel_id
        else:raise ValueError('Invalid notification destination')
        if message.get('id')!=message_id:raise ValueError('Notification message identity mismatch')
        record=self._record(message,destination,require_mention,allowed)
        if record:self.store.ingest_event(conversation,[record])

    def recent(self,destination,since=None):
        if destination['kind']=='chat':
            return self.graph.messages(destination['chat_id'],since=since)
        return self.graph.channel_replies(destination['team_id'],destination['channel_id'],destination['parent_id'])

    def message(self,destination,message_id):
        if destination['kind']=='chat':
            return self.graph.get_chat_message(destination['chat_id'],message_id)
        return self.graph.get_channel_message(destination['team_id'],destination['channel_id'],destination['parent_id'],
            None if message_id==destination['parent_id'] else message_id)
