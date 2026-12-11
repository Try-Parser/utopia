"""Optional channel access, isolated from the ordinary chat sign-in."""
import hashlib
import json
import time

from .graph import ApiError, BASE_SCOPES, CHANNEL_SCOPES, CHANNEL_WINDOW_SECONDS, GraphClient, RequestDeadline

MAX_TEAMS = 20
MAX_CHANNELS = 80
MAX_MEMBERS = 200
REFRESH_SECONDS = 300
MAX_DISCOVERY_CALLS = 6
DISCOVERY_SECONDS = 8
_CHANNEL_METHODS = frozenset(('joined_teams', 'channels', 'channel_members',
    'channel_metadata_page', 'get_channel_message', 'channel_messages', 'channel_replies', 'channel_window', 'send_channel'))
_DESTINATION_METHODS = frozenset(('message_context','message_hosted_contents',
                                'message_hosted_content','set_message_reaction'))


def channel_resource(resource):
    return isinstance(resource, str) and resource.startswith('/teams/')


def granted_scopes(status):
    value = status.get('scopes', '')
    if isinstance(value, str):return set(value.split())
    if isinstance(value, (tuple, list)) and all(isinstance(item, str) for item in value):return set(value)
    return set()


def sign_in_status(graph):
    try:
        value = graph.oauth.status()
        return value if isinstance(value, dict) else {}
    except (AttributeError, ApiError, ValueError, OSError):
        return {}


def vault_revision(graph, status):
    """A token-file change can clear a prior denied optional capability."""
    stamp = 0
    try:
        info=graph.oauth.vault.path.stat()
        stamp=(info.st_mtime_ns,info.st_size,info.st_ino)
    except (AttributeError, OSError):pass
    data = (status.get('signed_in'), status.get('identity_id'), sorted(granted_scopes(status)), stamp)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:24]


class _ChannelClient:
    def __init__(self, router):self.router = router

    def __getattr__(self, name):
        def invoke(*args, **kwargs):
            window_deadline = time.monotonic() + CHANNEL_WINDOW_SECONDS if name == 'channel_window' else None
            client = self.router._channel_client()
            # Paged Graph reads validate the pinned identity when they acquire
            # their token. Keep refresh and lock waits inside the same deadline.
            bounded_read = isinstance(client, GraphClient) and name in ('channel_metadata_page', 'channel_window')
            if bounded_read and name == 'channel_window':
                kwargs['deadline'] = window_deadline
            token=getattr(getattr(client,'oauth',None),'access_token',None)
            if callable(token) and not bounded_read:
                try:
                    if isinstance(client,GraphClient):token(expected_identity=client.expected_identity)
                    else:token()
                except ApiError as error:
                    if error.status in (400,401,403):
                        self.router._denied=self.router.channel_access_status()['revision']
                        raise ApiError('Channel sign-in needs renewal; ordinary chat access is unchanged',status=401) from None
                    raise
            try:
                if name=='channel_metadata_page' and not callable(getattr(client,name,None)):
                    # Non-network injected adapters preserve the original testing interface.
                    kind,team,channel=args
                    if kwargs.get('continuation') is not None:raise ApiError('Metadata adapter cannot resume pages')
                    rows=(client.joined_teams() if kind=='teams' else client.channels(team) if kind=='channels'
                          else client.channel_members(team,channel))
                    return {'rows':rows,'next':None}
                return getattr(client, name)(*args, **kwargs)
            except ApiError as error:
                if error.status == 401 or error.status == 403 and (name == 'joined_teams' or name=='channel_metadata_page' and args[0]=='teams'):
                    self.router._denied = self.router.channel_access_status()['revision']
                raise
        return invoke


class GraphRouter:
    """Only approved same-owner channel operations use the optional vault."""
    def __init__(self, base_graph, channel_graph=None, file_access=None):
        self.base_graph, self.channel_graph = base_graph, channel_graph
        self.file_access = file_access   # attachments.FileAccess: the optional files sign-in, or None.
        self._denied = None
        self._proxy = _ChannelClient(self)
        self._bound_owner = None

    def __getattr__(self, name):
        if name in _CHANNEL_METHODS:return getattr(self._proxy, name)
        if name in _DESTINATION_METHODS:
            def invoke(destination,*args,**kwargs):
                kind=destination.get('kind') if isinstance(destination,dict) else None
                if kind not in ('chat','channel'):raise ApiError('Invalid Teams destination')
                client=self._proxy if kind=='channel' else self.base_graph
                return getattr(client,name)(destination,*args,**kwargs)
            return invoke
        return getattr(self.base_graph, name)

    def me(self):
        value=self.base_graph.me()
        identity=value.get('id') if isinstance(value,dict) else None
        if not isinstance(identity,str) or not identity:raise ApiError('Chat owner identity is unavailable')
        if self._bound_owner is not None and identity!=self._bound_owner:
            raise ApiError('Chat account changed; restart the account session',status=401)
        self._bound_owner=identity
        return value

    def owner_identity(self):return self._bound_owner or sign_in_status(self.base_graph).get('identity_id')

    def channel_access_status(self):
        base = sign_in_status(self.base_graph)
        if self._bound_owner is not None and base.get('identity_id')!=self._bound_owner:
            return {'state':'wrong_account','missing_scopes':[],
                    'reason':'Restart after changing the chat account.','revision':'changed-chat-owner'}
        base_scopes = granted_scopes(base)
        # Existing installations with explicit channel scopes keep their vault.
        legacy = (base.get('signed_in') is True and base.get('identity_id')
                  and CHANNEL_SCOPES.issubset(base_scopes))
        graph = self.base_graph if legacy else self.channel_graph
        channel = sign_in_status(graph) if graph is not None else {}
        granted = granted_scopes(channel)
        missing = sorted(CHANNEL_SCOPES - granted)
        revision = vault_revision(graph, channel) if graph is not None else 'unconfigured'
        if (not base.get('signed_in') or not base.get('identity_id')
                or not channel.get('signed_in') or not channel.get('identity_id') or missing):
            return {'state':'permission_required', 'missing_scopes':missing or sorted(CHANNEL_SCOPES),
                    'reason':'Channel sign-in and approval are required.', 'revision':revision}
        if channel['identity_id'] != base['identity_id']:
            return {'state':'wrong_account', 'missing_scopes':[],
                    'reason':'Use the same Microsoft account as the chat sign-in.', 'revision':revision}
        if self._denied == revision:
            return {'state':'permission_required', 'missing_scopes':[],
                    'reason':'Microsoft denied channel access. Renew channel approval.', 'revision':revision}
        return {'state':'ready', 'missing_scopes':[], 'reason':None, 'revision':revision}

    def _channel_client(self):
        if self.channel_access_status()['state'] != 'ready':
            raise ApiError('Channel approval is unavailable; ordinary chat access is unchanged', status=403)
        base = sign_in_status(self.base_graph)
        client=self.base_graph if CHANNEL_SCOPES.issubset(granted_scopes(base)) else self.channel_graph
        if isinstance(client,GraphClient):client.expected_identity=self.owner_identity()
        return client

    def for_resource(self, resource):
        return self._proxy if channel_resource(resource) else self.base_graph

    def subscriptions(self):
        rows = list(self.base_graph.subscriptions())
        if self.channel_access_status()['state'] == 'ready' and self._channel_client() is not self.base_graph:
            try:rows.extend(self._proxy.subscriptions())
            except ApiError:pass  # Optional approval never takes ordinary chats offline.
        unique = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                raise ApiError('Microsoft returned an invalid subscription list')
            previous = unique.get(row['id'])
            if previous is not None and any(previous.get(k) != row.get(k) for k in
                    ('resource','notificationUrl','applicationId','creatorId')):
                raise ApiError('Microsoft subscription ownership is inconsistent')
            unique[row['id']] = row
        return list(unique.values())


class ChannelDiscovery:
    """Read authoritative work rosters; no remote work runs in the constructor."""
    def __init__(self, config, graph, membership, clock=time.time):
        self.config, self.graph, self.membership, self.clock = config, graph, membership, clock
        self._entries = []
        self._next = 0
        self._access = None
        self._job = None
        self._status = {'state':'disabled','teams_checked':0,'channels_checked':0,'eligible_channels':0}

    @staticmethod
    def _task(kind,identity=None):
        return {'kind':kind,'identity':identity,'next':None,'visited':set(),'pages':0,'bytes':0,'rows':[]}

    def status(self):return json.loads(json.dumps(self._status))

    def refresh(self, enabled=False, force=False):
        if enabled is not True:
            self._entries=[];self._job=None;self._next=0
            self._status={'state':'disabled','teams_checked':0,'channels_checked':0,'eligible_channels':0}
            return []
        access=self.graph.channel_access_status() if callable(getattr(self.graph,'channel_access_status',None)) else {'state':'ready'}
        fingerprint=(access.get('state'),access.get('revision'))
        if access.get('state')!='ready':
            self._entries=[];self._job=None
            self._status={'state':access.get('state','permission_required'),'teams_checked':0,
                'channels_checked':0,'eligible_channels':0,'reason':access.get('reason','Channel access is unavailable.')}
            self._access=fingerprint
            return []
        if not force and self._access==fingerprint and self.clock()<self._next:
            return json.loads(json.dumps(self._entries))
        if force or self._access!=fingerprint or self._job is None:
            self._job={'tasks':[self._task('teams')],'entries':{},'seen':set(),'teams':set(),
                'status':{'teams_checked':0,'channels_checked':0,'blocked_channels':0,
                    'unavailable_channels':0,'limited':False}}
            self._access=fingerprint
        job=self._job;status=job['status'];deadline=time.monotonic()+DISCOVERY_SECONDS;calls=0
        current={(entry['team_id'],entry['channel_id']):entry for entry in self._entries}
        try:
            owner=self.graph.owner_identity() if callable(getattr(self.graph,'owner_identity',None)) else self.graph.me().get('id')
            if not isinstance(owner,str) or not owner:raise ApiError('Channel owner identity is unavailable')
            while job['tasks'] and calls<MAX_DISCOVERY_CALLS and time.monotonic()<deadline:
                task=job['tasks'].pop(0);kind=task['kind'];identity=task['identity'];calls+=1
                team,channel=(identity if kind=='members' else (identity,None))
                if kind=='members' and not task['pages']:current.pop(identity,None)
                try:
                    page=self.graph.channel_metadata_page(kind,team,channel,
                        continuation=task['next'],deadline=deadline)
                except RequestDeadline:
                    job['tasks'].insert(0,task)
                    break
                except ApiError as error:
                    if kind=='teams' or error.status in (401,429):raise
                    status['unavailable_channels']+=1;current.pop(identity,None)
                    continue
                rows=page.get('rows');next_link=page.get('next')
                if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
                    raise ApiError('Channel metadata is unavailable')
                if next_link is not None and (not isinstance(next_link,str) or next_link in task['visited']):
                    raise ApiError('Channel metadata pagination is incomplete')
                task['pages']+=1;task['bytes']+=len(json.dumps(rows).encode('utf-8'))
                if task['pages']>50 or task['bytes']>16*1024*1024:
                    status['limited']=True
                    if kind=='members':status['blocked_channels']+=1
                    else:status['unavailable_channels']+=1
                    continue
                if next_link:task['visited'].add(next_link)
                if kind=='teams':
                    for row in rows:
                        value=row.get('id')
                        if not isinstance(value,str) or not value:raise ApiError('Team identity is unavailable')
                        if value in job['teams']:continue
                        if len(job['teams'])>=MAX_TEAMS:status['limited']=True;continue
                        job['teams'].add(value);job['tasks'].append(self._task('channels',value))
                    if next_link and len(job['teams'])>=MAX_TEAMS:
                        status['limited']=True;next_link=None
                elif kind=='channels':
                    for row in rows:
                        value=row.get('id')
                        if not isinstance(value,str) or not value:raise ApiError('Channel identity is unavailable')
                        pair=(identity,value)
                        if pair in job['seen']:continue
                        if len(job['seen'])>=MAX_CHANNELS:status['limited']=True;continue
                        job['seen'].add(pair);job['tasks'].append(self._task('members',pair))
                    if next_link and len(job['seen'])>=MAX_CHANNELS:
                        status['limited']=True;next_link=None
                    if not next_link:status['teams_checked']+=1
                else:
                    task['rows'].extend(rows)
                    members=task['rows']
                    if len(members)>MAX_MEMBERS or not all(self.membership.allows(member) for member in rows):
                        if len(members)>MAX_MEMBERS:status['limited']=True
                        status['blocked_channels']+=1;status['channels_checked']+=1
                        continue
                    if not next_link:
                        status['channels_checked']+=1
                        if not members or owner not in {member.get('userId') for member in members}:
                            status['blocked_channels']+=1
                            continue
                        job['entries'][identity]={'team_id':team,'channel_id':channel,
                            'allowed_users':sorted({member['userId'] for member in members})}
                if next_link:
                    task['next']=next_link;job['tasks'].insert(0,task)
            pending=bool(job['tasks'])
            if pending:
                current.update(job['entries']);self._entries=list(current.values());self._next=self.clock()+5
            else:
                self._entries=list(job['entries'].values());self._job=None;self._next=self.clock()+REFRESH_SECONDS
            self._status={**status,'state':'discovering' if pending else 'limited' if status['limited'] else 'partial' if status['unavailable_channels'] else 'ready',
                'eligible_channels':len(self._entries),'pending':pending,'next_check':self._next,'calls_last_pass':calls}
        except (ApiError,ValueError,TypeError,KeyError) as error:
            self._entries=[];self._job=None;self._next=self.clock()+max(60,getattr(error,'retry_after',None) or REFRESH_SECONDS)
            self._status={**status,'eligible_channels':0,'pending':False,
                'state':'permission_required' if getattr(error,'status',None) in (401,403) else 'unavailable',
                'reason':'Channel discovery needs approval.' if getattr(error,'status',None) in (401,403) else 'Channel discovery is temporarily unavailable.'}
        return json.loads(json.dumps(self._entries))
