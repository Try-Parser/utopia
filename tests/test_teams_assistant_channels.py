"""Optional channel credentials, trusted source discovery and bounded windows."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.channels import GraphRouter,ChannelDiscovery,MAX_TEAMS,MAX_CHANNELS,MAX_MEMBERS,REFRESH_SECONDS
from teams_assistant.graph import ApiError,BASE_SCOPES,CHANNEL_SCOPES,GraphClient,GRAPH,RequestDeadline
from teams_assistant.membership import MembershipPolicy
import test_teams_assistant_graph as graph_tests

OWNER='33333333-3333-4333-8333-333333333333'
OTHER='44444444-4444-4444-8444-444444444444'
TENANT='22222222-2222-4222-8222-222222222222'
GRANTS=' '.join([*BASE_SCOPES,*sorted(CHANNEL_SCOPES)])

class OAuth:
    def __init__(self,owner=OWNER,scopes=GRANTS,signed_in=True):
        self.value={'signed_in':signed_in,'identity_id':owner,'scopes':scopes}
    def status(self):return dict(self.value)

class Graph:
    def __init__(self,oauth=None):
        self.oauth=oauth or OAuth();self.calls=[];self.error=None;self.remote=[]
        self.team_rows=[{'id':'team'}];self.channel_rows=[{'id':'channel'}]
        self.roster=[{'userId':OWNER,'tenantId':TENANT,'roles':[]},{'userId':OTHER,'tenantId':TENANT,'roles':[]}]
    def me(self):self.calls.append(('me',));return {'id':self.oauth.value['identity_id']}
    def chats(self):self.calls.append(('chats',));return ['chat']
    def joined_teams(self):
        self.calls.append(('teams',))
        if self.error:raise self.error
        return self.team_rows
    def channels(self,team):self.calls.append(('channels',team));return self.channel_rows
    def channel_members(self,team,channel):self.calls.append(('members',team,channel));return self.roster
    def send_channel(self,*args):self.calls.append(('send',*args));return {'id':'sent'}
    def subscriptions(self):self.calls.append(('subscriptions',));return self.remote
    def create_subscription(self,*args):self.calls.append(('create',*args));return {'id':'sub'}
    def renew_subscription(self,*args):self.calls.append(('renew',*args));return {}
    def delete_subscription(self,*args):self.calls.append(('delete',*args))

class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.base=Graph(OAuth(scopes=' '.join(BASE_SCOPES)))
        self.extra=Graph()
        self.router=GraphRouter(self.base,self.extra)
        self.now=1000
        self.discovery=ChannelDiscovery({},self.router,MembershipPolicy({'tenant_id':TENANT}),clock=lambda:self.now)

    def test_reference_access_and_rosters(self):
        raw=(ROOT/'apps/teams-assistant/channel-access.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),CONTRACT_HASH)
        c=json.loads(raw)
        self.assertEqual(c['limits'],{'teams':MAX_TEAMS,'channels':MAX_CHANNELS,'members':MAX_MEMBERS,'cache_seconds':REFRESH_SECONDS})
        for vector in c['access']:
            channel=Graph(OAuth(owner=OTHER if vector.get('different_owner') else OWNER,
                signed_in=vector.get('channel_signed_in',True),
                scopes=' '.join(scope for scope in GRANTS.split() if scope!=vector.get('omit_scope'))))
            self.assertEqual(GraphRouter(self.base,channel).channel_access_status()['state'],vector['expected'])
        for vector in c['rosters']:
            self.extra.roster=[{'userId':OWNER if vector['owner_present'] else OTHER,
                'tenantId':TENANT if vector['trusted'] else '55555555-5555-4555-8555-555555555555','roles':[]}]
            found=self.discovery.refresh(enabled=True,force=True)
            self.assertEqual(bool(found),vector['allowed'])

    def test_constructor_status_and_missing_approval_never_call_graph_or_block_chat(self):
        self.extra.oauth.value['signed_in']=False
        self.assertEqual(self.router.channel_access_status()['state'],'permission_required')
        self.assertEqual(self.discovery.refresh(enabled=True),[])
        self.assertEqual(self.extra.calls,[])
        self.assertEqual(self.router.chats(),['chat'])
        with self.assertRaises(ApiError):self.router.send_channel('t','c','p','hello')
        self.assertEqual(self.extra.calls,[])

    def test_wrong_account_is_never_a_channel_source_or_send_target(self):
        self.extra.oauth.value['identity_id']=OTHER
        self.assertEqual(self.discovery.refresh(enabled=True),[])
        with self.assertRaises(ApiError):self.router.for_resource('/teams/t/channels/c/messages').create_subscription('ignored')
        self.assertEqual(self.extra.calls,[])
        self.assertEqual(self.router.chats(),['chat'])

    def test_channel_operations_route_to_optional_client_and_legacy_grants_work(self):
        self.router.send_channel('t','c','p','hello')
        self.router.for_resource('/teams/t/channels/c/messages').renew_subscription('sub','expiry')
        self.router.for_resource('/chats/a/messages').delete_subscription('base-sub')
        self.assertEqual([x[0] for x in self.extra.calls],['send','renew'])
        self.assertEqual(self.base.calls,[('delete','base-sub')])
        legacy=Graph()
        GraphRouter(legacy,None).send_channel('t','c','p','hello')
        self.assertEqual(legacy.calls[0][0],'send')

    def test_destination_media_context_and_reactions_use_the_approved_channel_client(self):
        names=('message_context','message_hosted_contents','message_hosted_content','set_message_reaction')
        for graph in (self.base,self.extra):
            for name in names:
                def capture(destination,*args,_name=name,_graph=graph,**kwargs):
                    _graph.calls.append((_name,destination['kind']))
                    return []
                setattr(graph,name,capture)
        for name in names:
            getattr(self.router,name)({'kind':'channel'},'source')
        self.assertEqual(self.base.calls,[])
        self.assertEqual([row[0] for row in self.extra.calls],list(names))
        self.extra.oauth.value['identity_id']=OTHER
        for name in names:
            with self.assertRaises(ApiError):getattr(self.router,name)({'kind':'channel'},'source')
            getattr(self.router,name)({'kind':'chat'},'source')
        self.assertEqual([row[0] for row in self.base.calls],list(names))
        self.assertEqual(len(self.extra.calls),len(names))

    def test_channel_denial_is_scoped_and_new_saved_login_clears_it(self):
        self.extra.error=ApiError('denied',status=401)
        with self.assertRaises(ApiError):self.router.joined_teams()
        self.assertEqual(self.router.channel_access_status()['state'],'permission_required')
        self.assertEqual(self.router.chats(),['chat'])
        self.extra.error=None
        self.extra.oauth.value['scopes']=GRANTS+' extra-fixture-scope'
        self.assertEqual(self.router.channel_access_status()['state'],'ready')
        self.assertEqual(len(self.router.joined_teams()),1)

    def test_refresh_invalid_grant_becomes_optional_renewal_without_breaking_chat(self):
        def expired():raise ApiError('Refresh rejected',status=400)
        self.extra.oauth.access_token=expired
        with self.assertRaises(ApiError) as raised:self.router.joined_teams()
        self.assertEqual(raised.exception.status,401)
        self.assertEqual(self.router.channel_access_status()['state'],'permission_required')
        self.assertEqual(self.extra.calls,[])
        self.assertEqual(self.router.chats(),['chat'])

    def test_new_token_file_clears_denial_without_changing_account_or_scopes(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'tokens';path.write_bytes(b'first')
            self.extra.oauth.vault=SimpleNamespace(path=path)
            self.extra.error=ApiError('revoked',status=401)
            with self.assertRaises(ApiError):self.router.joined_teams()
            self.assertEqual(self.router.channel_access_status()['state'],'permission_required')
            path.write_bytes(b'newer saved token')
            self.extra.error=None
            self.assertEqual(self.router.channel_access_status()['state'],'ready')

    def test_one_inaccessible_channel_does_not_revoke_other_channel_access(self):
        self.extra.channel_rows=[{'id':'private'},{'id':'permitted'}]
        def members(team,channel):
            if channel=='private':raise ApiError('not a participant',status=403)
            return self.extra.roster
        self.extra.channel_members=members
        entries=self.discovery.refresh(enabled=True)
        self.assertEqual([row['channel_id'] for row in entries],['permitted'])
        self.assertEqual(self.discovery.status()['state'],'partial')
        self.assertEqual(self.router.channel_access_status()['state'],'ready')

    def test_discovery_is_cached_and_requires_current_trusted_owner_roster(self):
        found=self.discovery.refresh(enabled=True)
        self.assertEqual(found,[{'team_id':'team','channel_id':'channel','allowed_users':sorted((OWNER,OTHER))}])
        count=len(self.extra.calls)
        self.assertEqual(self.discovery.refresh(enabled=True),found)
        self.assertEqual(len(self.extra.calls),count)
        self.extra.roster[1]['roles']=['guest']
        self.now+=301
        self.assertEqual(self.discovery.refresh(enabled=True),[])
        self.assertEqual(self.discovery.status()['blocked_channels'],1)
        self.assertEqual(self.discovery.refresh(enabled=False),[])

    def test_discovery_bounds_and_resource_denial_remain_visible(self):
        self.extra.team_rows=[{'id':'t'+str(i)} for i in range(MAX_TEAMS+1)]
        self.extra.channel_rows=[]
        self.discovery.refresh(enabled=True)
        while self.discovery.status().get('pending'):
            self.assertLessEqual(self.discovery.status()['calls_last_pass'],6)
            self.now+=6;self.discovery.refresh(enabled=True)
        self.assertEqual(self.discovery.status()['state'],'limited')
        self.assertEqual(self.discovery.status()['teams_checked'],MAX_TEAMS)
        self.extra.team_rows=[{'id':'team'}]
        self.extra.channel_rows=[{'id':'c'+str(i)} for i in range(MAX_CHANNELS+1)]
        self.discovery.refresh(enabled=True,force=True)
        while self.discovery.status().get('pending'):
            self.assertLessEqual(self.discovery.status()['calls_last_pass'],6)
            self.now+=6;self.discovery.refresh(enabled=True)
        self.assertEqual(self.discovery.status()['channels_checked'],MAX_CHANNELS)
        self.assertTrue(self.discovery.status()['limited'])
        self.extra.roster=[{'userId':OWNER,'tenantId':TENANT,'roles':[]}]*201
        self.discovery.refresh(enabled=True,force=True)
        while self.discovery.status().get('pending'):
            self.now+=6;self.discovery.refresh(enabled=True)
        self.assertEqual(self.discovery.refresh(enabled=True),[])
        self.assertGreater(self.discovery.status()['blocked_channels'],0)

    def test_runtime_channel_identity_stays_bound_to_the_started_owner(self):
        self.router.me()
        self.base.oauth.value['identity_id']=OTHER
        self.extra.oauth.value['identity_id']=OTHER
        self.assertEqual(self.router.channel_access_status()['state'],'wrong_account')
        with self.assertRaises(ApiError):self.router.send_channel('t','c','p','hello')

    def test_subscription_lists_merge_without_duplicate_or_inconsistent_ownership(self):
        row={'id':'s','resource':'/chats/a/messages'}
        self.base.remote=[row];self.extra.remote=[dict(row),{'id':'c','resource':'/teams/t/channels/c/messages'}]
        self.assertEqual(len(self.router.subscriptions()),2)
        self.extra.remote[0]['resource']='/chats/other/messages'
        with self.assertRaises(ApiError):self.router.subscriptions()

class PagedDiscoveryTests(unittest.TestCase):
    """Exercise the real GraphClient network boundary, not fake list methods."""
    def run_pages(self,duration=2,outsider=False,bad_link=None,channel_pages=1):
        tick=[0.0];wire=[]
        class Tokens(OAuth):
            def access_token(self,expected_identity=None):
                if expected_identity!=OWNER:raise AssertionError('owner must be pinned')
                return 'fixture-access'
        def transport(method,url,**kwargs):
            wire.append((url,kwargs['timeout']))
            elapsed=min(duration,kwargs['timeout']);tick[0]+=elapsed
            if elapsed<duration:raise TimeoutError()
            if '/joinedTeams' in url:
                page=int(url.rsplit('=',1)[1]) if '?page=' in url else 0
                result={'value':[{'id':'t'+str(page)}]}
                if page<6:result['@odata.nextLink']=bad_link or GRAPH+'/me/joinedTeams?page='+str(page+1)
            elif '/allMembers' in url:
                page=int(url.rsplit('=',1)[1]) if '?page=' in url else 0
                member={'userId':OWNER,'tenantId':TENANT,'roles':[]}
                if page==6 and outsider:member['roles']=['guest']
                result={'value':[member]}
                if page<6:result['@odata.nextLink']=url.split('?')[0]+'?page='+str(page+1)
            else:
                page=int(url.rsplit('=',1)[1]) if '?page=' in url else 0
                result={'value':[{'id':'c' if channel_pages==1 else 'c'+str(page)}] if '/t0/' in url else []}
                if '/t0/' in url and page<channel_pages-1:
                    result['@odata.nextLink']=GRAPH+'/teams/t0/channels?page='+str(page+1)
            return 200,{},json.dumps(result).encode()
        base=Graph(OAuth(scopes=' '.join(BASE_SCOPES)))
        router=GraphRouter(base,GraphClient(Tokens(),transport))
        discovery=ChannelDiscovery({},router,MembershipPolicy({'tenant_id':TENANT}),clock=lambda:tick[0])
        return discovery,tick,wire,base

    def test_seven_wire_pages_resume_with_deadline_and_actual_request_limit(self):
        for duration in (2,0.1):
            discovery,tick,wire,base=self.run_pages(duration)
            with patch('teams_assistant.channels.time.monotonic',side_effect=lambda:tick[0]):
                entries=[]
                for _ in range(20):
                    before=len(wire);started=tick[0]
                    entries=discovery.refresh(enabled=True)
                    self.assertLessEqual(len(wire)-before,6)
                    self.assertLessEqual(tick[0]-started,8)
                    if len([url for url,_ in wire if '/allMembers' in url])<7:self.assertEqual(entries,[])
                    if not discovery.status().get('pending'):break
                    tick[0]+=6
                self.assertEqual([entry['channel_id'] for entry in entries],['c'])
            self.assertEqual(len([url for url,_ in wire if '/joinedTeams' in url]),7)
            self.assertTrue(any('/joinedTeams?page=6' in url for url,_ in wire))
            self.assertEqual(base.chats(),['chat'])

    def test_channel_list_pages_also_resume_without_losing_later_channels(self):
        discovery,tick,wire,_=self.run_pages(0.1,channel_pages=2)
        with patch('teams_assistant.channels.time.monotonic',side_effect=lambda:tick[0]):
            for _ in range(20):
                before=len(wire)
                entries=discovery.refresh(enabled=True)
                self.assertLessEqual(len(wire)-before,6)
                if not discovery.status().get('pending'):break
                tick[0]+=6
        self.assertEqual({entry['channel_id'] for entry in entries},{'c0','c1'})
        self.assertTrue(any('/channels?page=1' in url for url,_ in wire))
        self.assertEqual(len([url for url,_ in wire if '/allMembers' in url]),14)

    def test_real_oauth_refresh_consumes_remaining_deadline_and_resumes_without_data_loss(self):
        from teams_assistant.graph import OAuthClient,TokenVault
        with tempfile.TemporaryDirectory() as directory:
            tick=[0.0];refresh=[];data=[]
            vault=TokenVault(Path(directory)/'tokens',graph_tests.Adapter())
            vault.save({'client_id':graph_tests.CLIENT,'tenant_id':TENANT,'identity_id':OWNER,
                'refresh_token':'fixture-refresh','access_token':'fixture-old','expires_at':0,'scopes':GRANTS})
            def oauth_wire(method,url,**kwargs):
                refresh.append(kwargs['timeout']);tick[0]+=8
                return 200,{},json.dumps({'access_token':'fixture-new','refresh_token':'fixture-refresh',
                    'expires_in':3600,'scope':GRANTS}).encode()
            def data_wire(method,url,**kwargs):
                data.append((url,kwargs['timeout']))
                return 200,{},b'{"value":[]}'
            oauth=OAuthClient({'client_id':graph_tests.CLIENT,'tenant_id':TENANT,'graph_scopes':sorted(CHANNEL_SCOPES)},vault,oauth_wire)
            base=Graph(OAuth(scopes=' '.join(BASE_SCOPES)))
            discovery=ChannelDiscovery({},GraphRouter(base,GraphClient(oauth,data_wire)),
                MembershipPolicy({'tenant_id':TENANT}),clock=lambda:tick[0])
            with patch('teams_assistant.channels.time.monotonic',side_effect=lambda:tick[0]):
                self.assertEqual(discovery.refresh(enabled=True),[])
                self.assertEqual(refresh,[8])
                self.assertEqual(data,[])
                self.assertTrue(discovery.status()['pending'])
                tick[0]+=6
                self.assertEqual(discovery.refresh(enabled=True),[])
                self.assertEqual(discovery.status()['state'],'ready')
            self.assertEqual(len(data),1)
            self.assertLessEqual(data[0][1],8)
            self.assertEqual(base.chats(),['chat'])

    def test_last_roster_page_outsider_never_becomes_approved(self):
        discovery,tick,wire,_=self.run_pages(2,outsider=True)
        with patch('teams_assistant.channels.time.monotonic',side_effect=lambda:tick[0]):
            for _ in range(20):
                self.assertEqual(discovery.refresh(enabled=True),[])
                if not discovery.status().get('pending'):break
                tick[0]+=6
        self.assertEqual(len([url for url,_ in wire if '/allMembers' in url]),7)
        self.assertEqual(discovery.status()['blocked_channels'],1)

    def test_untrusted_or_cross_resource_nextlink_never_receives_credentials(self):
        for link in ('https://elsewhere.invalid/v1.0/me/joinedTeams',GRAPH+'/me/chats?page=2'):
            discovery,tick,wire,base=self.run_pages(0.1,bad_link=link)
            with patch('teams_assistant.channels.time.monotonic',side_effect=lambda:tick[0]):
                self.assertEqual(discovery.refresh(enabled=True),[])
            self.assertEqual(len(wire),1)
            self.assertEqual(discovery.status()['state'],'unavailable')
            self.assertEqual(base.chats(),['chat'])

class ChannelWindowTests(unittest.TestCase):
    def client(self,*responses):
        transport=graph_tests.QueueTransport(*[(200,{},json.dumps(x).encode()) for x in responses])
        return GraphClient(graph_tests.FakeOAuth(),transport),transport

    def root(self,stamp,identity='root',replies=None):
        return {'id':identity,'createdDateTime':stamp,'lastModifiedDateTime':stamp,'replies':replies or []}

    def test_oauth_root_and_reply_pages_share_one_deadline_and_late_final_page_is_retried(self):
        from teams_assistant.graph import OAuthClient, TokenVault

        stamp = '2026-10-30T02:00:00Z'
        since = '2026-10-30T01:00:00Z'
        resource = GRAPH + '/teams/t/channels/c/messages'
        root = self.root(stamp)
        root['replies' + '@' + 'odata.nextLink'] = resource + '/root/replies?page=2'
        first_page = {'value': [root], '@odata.nextLink': resource + '?page=2'}
        requests = []
        elapsed = 0

        def refresh(method, url, *, timeout, **kwargs):
            nonlocal elapsed
            requests.append(('refresh', timeout))
            elapsed += 5
            tokens = {'access_token': 'fixture-new', 'expires_in': 3600, 'scope': GRANTS}
            return 200, {}, json.dumps(tokens).encode()

        pages = iter(((19, first_page), (3, {'value': []}), (4, {'value': []}),
                      (1, {'value': [self.root(stamp)]})))

        def fetch(method, url, *, timeout, **kwargs):
            nonlocal elapsed
            requests.append((url, timeout))
            duration, page = next(pages)
            elapsed += duration
            return 200, {}, json.dumps(page).encode()

        with tempfile.TemporaryDirectory() as directory:
            vault = TokenVault(Path(directory) / 'tokens', graph_tests.Adapter())
            vault.save({'client_id': graph_tests.CLIENT, 'tenant_id': TENANT, 'identity_id': OWNER,
                        'refresh_token': 'fixture-refresh', 'expires_at': 0, 'scopes': GRANTS})
            oauth = OAuthClient({'client_id': graph_tests.CLIENT, 'tenant_id': TENANT,
                                 'graph_scopes': sorted(CHANNEL_SCOPES)}, vault, refresh)
            router = GraphRouter(Graph(OAuth(scopes=' '.join(BASE_SCOPES))), GraphClient(oauth, fetch))
            with patch('teams_assistant.graph.time.monotonic', side_effect=lambda: elapsed):
                with self.assertRaises(RequestDeadline):
                    router.channel_window('t', 'c', since)
                self.assertEqual([timeout for _, timeout in requests], [30, 25, 6, 3])
                self.assertEqual([url for url, _ in requests[2:]], [root['replies' + '@' + 'odata.nextLink'],
                                                                    first_page['@odata.nextLink']])
                self.assertEqual(router.channel_window('t', 'c', since), [self.root(stamp)])
                self.assertEqual(requests[-1], (requests[1][0], 30))

    def test_recent_reply_keeps_old_root_and_stops_after_complete_older_chain(self):
        old='2026-10-29T01:00:00Z';new='2026-10-30T02:00:00Z'
        root=self.root(old,replies=[{'id':'reply','createdDateTime':new}])
        page={'value':[root,self.root(old,'older')],'@odata.nextLink':GRAPH+'/teams/t/channels/c/messages?$skiptoken=old'}
        client,transport=self.client(page)
        self.assertEqual(client.channel_window('t','c','2026-10-30T01:00:00Z'),[root])
        self.assertEqual(len(transport.calls),1)
        url=transport.calls[0][1]
        self.assertIn('%24expand=replies',url)
        self.assertNotIn('filter',url)

    def test_reply_continuation_is_exhausted_and_cross_resource_is_refused(self):
        new='2026-10-30T02:00:00Z'
        root=self.root(new);root[('replies'+'@'+'odata.nextLink')]=GRAPH+'/teams/t/channels/c/messages/root/replies?$skiptoken=next'
        client,_=self.client({'value':[root]},{'value':[{'id':'r','createdDateTime':new}]})
        self.assertEqual(len(client.channel_window('t','c','2026-10-30T01:00:00Z')[0]['replies']),1)
        root[('replies'+'@'+'odata.nextLink')]=GRAPH+'/teams/t/channels/other/messages/root/replies'
        client,_=self.client({'value':[root]})
        with self.assertRaises(ApiError):client.channel_window('t','c','2026-10-30T01:00:00Z')

    def test_incomplete_or_unbounded_window_never_looks_complete(self):
        client,_=self.client({'value':[{'id':'root','createdDateTime':'2026-10-30T02:00:00Z'}]})
        with self.assertRaises(ApiError):client.channel_window('t','c','2026-10-30T01:00:00Z')
        pages=[{'value':[],'@odata.nextLink':GRAPH+'/teams/t/channels/c/messages?$skiptoken='+str(i)} for i in range(4)]
        client,_=self.client(*pages)
        with self.assertRaises(ApiError):client.channel_window('t','c','2026-10-30T01:00:00Z')

    def test_malformed_continuations_cannot_advance_recovery(self):
        root=self.root('2026-10-30T02:00:00Z')
        for field in ('@odata.nextLink',('replies'+'@'+'odata.nextLink')):
            page={'value':[dict(root)]}
            if field.startswith('replies'):page['value'][0][field]=42
            else:page[field]=42
            client,_=self.client(page)
            with self.subTest(field=field),self.assertRaises(ApiError):
                client.channel_window('t','c','2026-10-30T01:00:00Z')

CONTRACT_HASH='72275ad58dd66423b23c7678e70c158154f3ea1183eafdfeb3da896dd8e41fd7'
if __name__=='__main__':unittest.main()
