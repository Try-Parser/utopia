"""Configure, sign in and run the local Teams project assistant."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

from teams_assistant.graph import ApiError, GraphClient, OAuthClient, TokenVault, CHANNEL_SCOPES, FILE_SCOPES
from teams_assistant.knowledge import Knowledge
from teams_assistant.provider import LocalAI, ProviderError
from teams_assistant.state import InstanceLock, StateError, Store
from teams_assistant.engine import Assistant
from teams_assistant.membership import MembershipPolicy
from teams_assistant.profiles import registration_key, state_directory
from teams_assistant.webhooks import WebhookRuntime, delivery_mode, validate_webhook
from teams_assistant.recovery import Backoff, StatusPublisher, PHASES, fresh_heartbeat, process_identity, report_timestamp
from teams_assistant.behavior import reply_behavior
from teams_assistant.behavior_settings import behavior_revision
from teams_assistant.behavior_updates import config_edit_lock, atomic_write_config, read_config_snapshot, BehaviorReloader
from teams_assistant import briefing, org_profile, worker_watchdog


def hidden_process_options():
    return {'creationflags': 0x08000000} if os.name == 'nt' else {}


def private_root():
    return Path(os.environ.get('LOCALAPPDATA',Path.home()/'.local/share'))/'Utopia'/'teams-assistant'


def protect_directory(root):
    root.mkdir(parents=True,exist_ok=True)
    if os.name=='nt':
        who=subprocess.run(['whoami','/user','/fo','csv','/nh'],capture_output=True,text=True,check=True,timeout=10,
                           **hidden_process_options()).stdout
        sid=re.search(r'S-1-5-[0-9-]+',who)
        if not sid:raise StateError('Could not establish the private workstation account')
        result=subprocess.run(['icacls',str(root),'/inheritance:r','/grant:r','*'+sid[0]+':(OI)(CI)F'],
                              capture_output=True,timeout=15,**hidden_process_options())
        if result.returncode:raise StateError('Could not secure the private state directory')
    else:
        os.chmod(root,0o700)


def discover_repositories(roots):
    results=[];seen=set();visited=0
    excluded={'worktrees','node_modules','.git','.claude','.codex','artifacts','target','build','dist','.venv','vendor','logs','test-results'}
    for root in roots:
        root=Path(root).expanduser().resolve()
        if not root.is_dir():continue
        stack=[(root,0)]
        while stack and visited<2500:
            current,depth=stack.pop();visited+=1
            if current.is_symlink():continue
            if (current/'.git').exists() and current not in seen:
                seen.add(current)
                results.append({'root':str(current),'name':current.name,'aliases':[current.name.replace('-',' ')]})
            if depth>=3:continue
            try:
                stack.extend((p,depth+1) for p in current.iterdir() if p.is_dir() and p.name not in excluded and not p.name.startswith('.') and not p.is_symlink())
            except OSError:continue
    return sorted(results,key=lambda r:r['root'].casefold())[:100]


def load_config(path):
    if path.stat().st_size>131072:raise ValueError('Configuration is too large')
    value=json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value,dict):raise ValueError('Invalid configuration')
    for key in ('client_id','tenant_id'):
        value[key]=str(uuid.UUID(value[key]))
    MembershipPolicy(value)
    if value.get('send_mode') not in ('auto','draft'):raise ValueError('Invalid send mode')
    if value.get('provider') not in ('auto','codex','claude'):raise ValueError('Invalid provider')
    if not isinstance(value.get('repositories'),list) or not value['repositories']:
        raise ValueError('Configure at least one project repository')
    interval=value.get('poll_seconds',30)
    if isinstance(interval,bool) or not isinstance(interval,(int,float)) or not 15<=interval<=3600:
        raise ValueError('Polling must be between 15 and 3600 seconds')
    value['state_dir']=str(state_directory(path,value))
    mode=delivery_mode(value)
    value['webhook']={**validate_webhook(value),'mode':mode}
    value['reply_behavior']=reply_behavior(value)
    # The organization profile (organization/atlassian/jenkins/connections sections); malformed values fail closed.
    org_profile.OrganizationProfile.from_config(value)
    if 'connections' in value:
        # Connection doctor settings (owner_email for the Console sign-in, reconnect limits): malformed values fail closed.
        from teams_assistant.connections import ConnectionDoctorError,ConnectionSettings
        try:ConnectionSettings.from_config(value)
        except ConnectionDoctorError as error:raise ValueError(str(error)) from None
    return value


def configure(args,path):
    if path.exists() and not args.replace:
        raise ValueError('Configuration exists; use --replace to change it')
    client=str(uuid.UUID(args.client_id));tenant=str(uuid.UUID(args.tenant_id))
    repositories=discover_repositories(args.projects_root)
    if not repositories:raise ValueError('No local Git repositories found under the supplied roots')
    protect_directory(path.parent)
    data={'version':1,'client_id':client,'tenant_id':tenant,'provider':args.provider,'send_mode':'auto',
          'poll_seconds':30,'max_replies_per_cycle':5,'pause_on_manual_reply':True,
          'webhook':{'public_url':args.webhook_url,'port':args.webhook_port},'progress_delay_seconds':8,
          'repositories':repositories,'allowed_users':[],'channels':[],'trusted_work_tenants':[],
          'atlassian':{'base_url':args.atlassian_site,'env_file':str(Path(args.atlassian_env).expanduser().resolve()) if args.atlassian_env else '',
                       'projects':args.jira_project or [],'spaces':args.confluence_space or []}}
    if args.webhook_mode is not None:data['webhook']['mode']=args.webhook_mode
    mode=delivery_mode(data)
    data['webhook']={**validate_webhook(data),'mode':mode}
    with InstanceLock(path.parent/'worker.lock'):
        with config_edit_lock(path):
            # Full settings keep worker -> edit lock order; live behavior edits
            # hold only the latter, so neither writer can erase the other's edit.
            before=None
            if path.exists():
                if not args.replace:raise ValueError('Configuration exists; use --replace to change it')
                before,previous=read_config_snapshot(path)
                old=load_config(path)
                data={**previous,**data}
                anchor=old.get('legacy_registration')
                if anchor is not None:data['legacy_registration']=anchor
                elif registration_key(old)!=registration_key(data):data['legacy_registration']=registration_key(old)
            state_directory(path,data)
            atomic_write_config(path,data,expected_bytes=before)
    print(json.dumps({'configured':True,'config':str(path),'repositories':len(repositories),'provider':args.provider,
                      'listens':'Approved work-account DMs and explicit group-chat mentions','send_mode':'auto','signed_in':False}))


def build_graph(config,root,oauth):
    """Optional channel and file grants never replace the existing chat credentials."""
    from teams_assistant.attachments import FileAccess
    from teams_assistant.channels import GraphRouter
    channel_config={**config,'graph_scopes':sorted(CHANNEL_SCOPES)}
    channel_oauth=OAuthClient(channel_config,TokenVault(Path(root)/'channel-tokens.dpapi'))
    files=GraphClient(OAuthClient({**config,'graph_scopes':sorted(FILE_SCOPES)},TokenVault(Path(root)/'file-tokens.dpapi')))
    base=GraphClient(oauth)
    return GraphRouter(base,GraphClient(channel_oauth),file_access=FileAccess(base,files))


# Optional sign-ins, each in its own vault: (scopes, vault, lock, what it enables, not-approved message).
OPTIONAL_SIGN_INS={
    'channels':(CHANNEL_SCOPES,'channel-tokens.dpapi','channel-login.lock','channel access',
                'Channel permissions are not approved yet. Complete Microsoft administrator approval, then try again. Chat replies can continue.'),
    'files':(FILE_SCOPES,'file-tokens.dpapi','file-login.lock','file reading',
             'File reading is not approved yet. Your organization may need to allow it first. Chat replies can continue.')}


def login_optional(config,root,kind):
    """Interactive optional consent, isolated from the running chat worker."""
    scopes,vault,lock,label,unapproved=OPTIONAL_SIGN_INS[kind]
    root=Path(root)
    with InstanceLock(root/lock):
        base=OAuthClient(config,TokenVault(root/'tokens.dpapi'))
        before=base.status()
        if before.get('signed_in') is not True or not before.get('identity_id'):
            raise ValueError('Sign in to your Teams chat account before enabling '+label+'.')
        optional=OAuthClient({**config,'graph_scopes':sorted(scopes)},TokenVault(root/vault))
        optional.login()
        # The expected base identity came from the original Microsoft sign-in.
        # Do not refresh or rewrite its vault while optional consent is running.
        owner=before['identity_id']
        optional_owner=GraphClient(optional).me().get('id')
        current=base.status()
        if (current.get('signed_in') is not True or current.get('identity_id')!=owner
                or optional_owner!=owner):
            raise ValueError(label[0].upper()+label[1:]+' must use the same Microsoft account as Teams chat. Sign in again with that account.')
        status=optional.status()
        if not scopes.issubset(set(str(status.get('scopes','')).split())):
            raise ValueError(unapproved)
        return status


def login_channels(config,root):
    return login_optional(config,root,'channels')


def login_files(config,root):
    return login_optional(config,root,'files')


def doctor(config,oauth,knowledge,ai,graph=None):
    result={'authentication':oauth.status(),'providers':ai.status(),
            'repositories':[{'name':r['name'],'exists':Path(r['root']).is_dir()} for r in config['repositories']],
            'source_status':knowledge.status(),'send_mode':config['send_mode'],
            'channels_configured':len(config.get('channels',[])),
            'trusted_work_tenants_configured':len(config.get('trusted_work_tenants',[])),
            # Which organization-specific capabilities have their profile values (booleans only, never the values).
            'organization_profile':org_profile.active().readiness()}
    if graph is not None:result['channel_access']=graph.channel_access_status()
    mode=delivery_mode(config)
    result['delivery']={'transport':'webhook','mode':mode,
                        'state':'automatic_relay_ready' if mode=='automatic' else
                                'configured' if config['webhook']['public_url'] else 'connection_required'}
    print(json.dumps(result,indent=2))


def install_startup(path):
    if os.name!='nt':raise ValueError('Automatic startup installation is supported on Windows')
    script=Path(__file__).resolve()
    pythonw=Path(sys.executable).with_name('pythonw.exe')
    executable=str(pythonw) if pythonw.exists() else sys.executable
    command=subprocess.list2cmdline([executable,str(script),'--config',str(path),'run'])
    result=subprocess.run(['schtasks.exe','/Create','/TN','Utopia Teams Project Assistant','/SC','ONLOGON','/TR',command,'/F'],
                          capture_output=True,timeout=30,**hidden_process_options())
    if result.returncode:raise StateError('Windows could not register the per-user startup task')
    print('Registered Utopia Teams Project Assistant for Windows sign-in.')


def run_worker(config, root, oauth, knowledge, ai, store, *, once=False, config_path=None):
    """Supervise only this worker's runtime, preserving durable intake boundaries."""
    started_at=datetime.now(timezone.utc).isoformat()
    base={'pid':os.getpid(),'started_at':started_at,'running':True,
          'mode':config['send_mode'],'transport':'webhook'}
    try:
        base['process_identity'] = process_identity(base['pid'])
    except OSError:
        pass  # A restricted OS probe must not interrupt message delivery.
    backoff=Backoff()
    reloader=BehaviorReloader(config_path,config) if config_path is not None else None
    try:
        worker_watchdog.recover_interrupted(store)   # A message that stopped the worker twice is held, not rerun.
    except Exception:
        pass  # Unreadable marks never stop replies; the message keeps its normal retry rules.
    watchdog=worker_watchdog.LoopWatchdog(worker_watchdog.stall_limit(config))
    lane_watchdogs={}   # One per answer lane, started once the assistant exists.
    briefing.record_offline_gap(root,store,started_at)   # Section 0: read the last stop before status.json is replaced.
    with StatusPublisher(root,base) as publisher:
        def behavior_status():
            return reloader.status() if reloader else {'applied_behavior_revision':behavior_revision(config),'behavior_reload_error':None}
        def progress(phase):
            publisher.publish({'delivery':store.counts(),'recovery':backoff.status(),**behavior_status()},phase=phase)
        publisher.publish({'state':'starting','delivery':store.counts(),'degraded':[],
                           'recovery':backoff.status(),**behavior_status()},phase='starting')
        try:
            assistant=Assistant(config,build_graph(config,root,oauth),knowledge,ai,store)
            from teams_assistant.lesson_learner import LessonLearner
            assistant.learning=LessonLearner(assistant)   # Live worker only: replay and benchmark runs never learn.
            briefings=briefing.Briefings(assistant)   # Live worker only: owner briefings and voice requests.
            def channel_status():
                access=assistant.graph.channel_access_status()
                coverage=assistant.channel_status() if callable(getattr(assistant,'channel_status',None)) else {}
                return {'channel_access':access if isinstance(access,dict) else {},
                        'channel_discovery':coverage if isinstance(coverage,dict) else {}}
            lane_watchdogs.update((lane,worker_watchdog.LoopWatchdog(limit,idle=lambda lane=lane:not assistant.lanes.busy(lane)))
                                  for lane,limit in (('N',worker_watchdog.stall_limit(config)),('Q',worker_watchdog.quick_limit(config))))
            watchdog.start()
            for lane_watchdog in lane_watchdogs.values():lane_watchdog.start()   # Each lane's answer has its own limit.
            def refresh_behavior():
                watchdog.stamp()   # Loop progress: every pass, every message and every backoff wait.
                if reloader:publisher.publish(reloader.refresh(assistant))
            def before_message(key=None):
                refresh_behavior()
                if key is not None:worker_watchdog.mark(store,key)
            assistant.before_message=before_message
            assistant.after_message=lambda key:worker_watchdog.finished(store)
            assistant.on_lane=worker_watchdog.lane_hook(store,lane_watchdogs)   # A started job stamps its lane.
            if getattr(knowledge,'action_state',None) is not None:
                # Fill the protected-remote heads cache once at startup (cold sweep of every watched remote),
                # so a person's first native run only re-reads what changed. Best effort, never blocks startup.
                from teams_assistant.native_agent import warm_native_watch
                threading.Thread(target=warm_native_watch,args=(config,knowledge.action_state),daemon=True,name='native-watch-warmup').start()
            while True:
                try:
                    progress('sign_in')
                    assistant.initialize()
                    refresh_behavior()
                    with WebhookRuntime(config,assistant.graph,assistant,root,progress_callback=progress) as runtime:
                        print('Teams assistant notification worker started. Stop with Ctrl+C.',flush=True)
                        while True:
                            refresh_behavior()
                            runtime.step()
                            delivery=runtime.status()
                            if delivery.get('state')=='relay_failed':
                                raise OSError('Owned relay requires restart')
                            if delivery.get('state')=='authentication_required':
                                raise ApiError('Microsoft sign-in needs attention',status=401)
                            degraded=[]
                            if delivery.get('error'):
                                degraded.append('Teams notification connection needs attention')
                            if delivery.get('state') in ('running','failed') and delivery.get('retry_at',0)<=time.time():
                                if delivery.get('state')=='running':backoff.recovered()
                                if store.pending(1):
                                    publisher.publish({'state':'answering','connection':delivery,
                                                       'delivery':store.counts(),'recovery':backoff.status()},phase='answering')
                                assistant.process(config.get('max_replies_per_cycle',5),wait=once)   # Live: a task run never blocks intake.
                                store.prune()
                            briefing.worker_pass(briefings,delivery)
                            publisher.publish({'state':'listening' if delivery.get('state')=='running' and not degraded else 'degraded',
                                               'delivery':store.counts(),'connection':delivery,'recovery':backoff.status(),
                                               'degraded':sorted(set(degraded+list(assistant.errors.values()))),**channel_status()},
                                              phase='listening' if delivery.get('state')=='running' else
                                                    'failed' if delivery.get('state')=='failed' else 'disconnected')
                            if once:return 0
                            runtime.wait(1)
                except (ApiError,ValueError,OSError) as error:
                    # Context exit closes our receiver and exact owned relay before
                    # any restart. Existing subscription reconciliation handles URL
                    # rotation and never duplicates an unknown Graph write.
                    auth=getattr(error,'status',None) in (401,403)
                    uncertain=(getattr(error,'uncertain',False) or str(error) in (
                        'Previous subscription outcome is unknown; automatic creation withheld',
                        'Previous subscription outcome is ambiguous; reconnect needs attention',
                        'Previous subscription ownership could not be verified'))
                    delay=backoff.fail(max(300,getattr(error,'retry_after',None) or 0) if auth
                                       else getattr(error,'retry_after',None))
                    phase='authentication_required' if auth else 'failed' if uncertain else 'reconnecting'
                    explanation=('Microsoft sign-in needs attention' if auth else
                                 'Subscription outcome unknown; automatic creation withheld' if uncertain else
                                 'Connection interrupted; retry scheduled')
                    publisher.publish({'state':'degraded','connection':{'state':phase,'error':explanation},
                                       'delivery':store.counts(),'recovery':backoff.status(),
                                       'degraded':[explanation]},phase=phase)
                    if once:return 1
                    # This waits locally. It does not poll Graph or open a browser.
                    while time.time()<backoff.next_attempt:
                        refresh_behavior()
                        time.sleep(min(1,max(0,backoff.next_attempt-time.time())))
        finally:
            watchdog.stop()
            for lane_watchdog in lane_watchdogs.values():lane_watchdog.stop()
            publisher.publish({'running':False,'state':'stopped'},phase='stopped')


def cli_status(root, config_path):
    """Combine the selected profile's last heartbeat with current process and delivery state."""
    from teams_assistant.desktop_diagnostics import read_counts
    state = root/'status.json'
    ledger = root/'delivery.sqlite3'
    if not state.exists() and not ledger.exists():
        return None
    report = {}
    try:
        if not state.is_symlink() and state.is_file() and state.stat().st_size <= 131072:
            value = json.loads(state.read_text(encoding='utf-8'))
            if isinstance(value, dict):
                report = value
    except (ValueError, OSError):
        pass
    at = report.get('at')
    started = report_timestamp(report.get('started_at'))
    alive = None
    if report.get('running') is False:
        alive = False
    elif report.get('running') is True:
        try:
            current = process_identity(report.get('pid'))
            if current is None:
                alive = False
            elif report.get('process_identity'):
                alive = current == report['process_identity']
            elif os.name == 'nt':
                # Older workers predate the birth marker. Verify the desktop command and PID creation.
                from teams_assistant.desktop_supervisor import _windows_worker
                birth = _windows_worker(report.get('pid'), config_path)
                if birth is not None and started > 0:
                    alive = birth <= started
        except (OSError, subprocess.SubprocessError):
            pass
    fresh = fresh_heartbeat(at, started, time.time())
    if alive is True and fresh and isinstance(report.get('phase'), str) and report['phase'] in PHASES:
        result = dict(report)
        result.pop('process_identity', None)
    else:
        state_name = 'stopped' if alive is False else 'stale' if alive is True else 'unverified'
        result = {'at': at if report_timestamp(at) else None, 'running': alive, 'state': state_name, 'phase': state_name}
    counts, unavailable = read_counts(ledger, 'replies', totals_only=True)
    result['delivery'] = None if unavailable else counts
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description='Reply naturally through Teams using local AI, with private data protected')
    parser.add_argument('--config',type=Path,default=private_root()/'config.json')
    sub=parser.add_subparsers(dest='command',required=True)
    setup=sub.add_parser('configure')
    setup.add_argument('--client-id',required=True);setup.add_argument('--tenant-id',required=True)
    setup.add_argument('--projects-root',type=Path,action='append',required=True)
    setup.add_argument('--provider',choices=('auto','codex','claude'),default='auto')
    setup.add_argument('--webhook-url',default='');setup.add_argument('--webhook-port',type=int,default=8791)
    setup.add_argument('--webhook-mode',choices=('automatic','manual'),default=None)
    setup.add_argument('--atlassian-site',default='')
    setup.add_argument('--atlassian-env',default='')
    setup.add_argument('--jira-project',action='append')
    setup.add_argument('--confluence-space',action='append')
    setup.add_argument('--replace',action='store_true')
    login=sub.add_parser('login');login.add_argument('--channels',action='store_true',
        help='Request optional channel access into a separate private sign-in; chat replies keep running')
    login.add_argument('--files',action='store_true',
        help='Approve reading files people attach to chat messages, in a separate private sign-in; chat replies keep running')
    sub.add_parser('doctor');sub.add_parser('install-startup')
    run=sub.add_parser('run');run.add_argument('--once',action='store_true');run.add_argument('--draft',action='store_true')
    sources=sub.add_parser('search');sources.add_argument('question')
    sub.add_parser('status')
    args=parser.parse_args(argv)
    path=args.config.expanduser().resolve()
    try:
        if args.command=='configure':
            configure(args,path);return 0
        config=load_config(path)
        if args.command != 'status':
            protect_directory(path.parent)
        # Organization values (hosts, workspace, people, environments) for this process; changes apply on restart.
        with org_profile.installed(org_profile.OrganizationProfile.from_config(config)):
            return run_command(args,path,config)
    except org_profile.OrganizationProfileError as error:
        # The message names the field and its rule, never the configured value.
        print('Organization profile is invalid: '+str(error),file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Teams assistant stopped.');return 0
    except (ApiError,ProviderError,StateError,ValueError,KeyError,OSError,subprocess.SubprocessError):
        print('Setup or runtime is not ready. Check private configuration, sign-in and doctor output.',file=sys.stderr)
        return 1


def run_command(args,path,config):
    """One CLI command for a loaded configuration, under its installed organization profile."""
    if args.command=='login':
        if args.channels or args.files:
            root=state_directory(path,config);protect_directory(root)
            identity=registration_key(config)
            (login_channels if args.channels else login_files)(config,root)
            what='channel' if args.channels else 'file reading'
            if registration_key(load_config(path))!=identity:
                raise ValueError('The application registration changed during '+what+' sign-in. Return to the current registration and try again.')
            print('Optional '+what+' sign-in saved for the same Teams account. Chat sign-in was not changed.')
            return 0
        with InstanceLock(path.parent/'worker.lock'):
            config=load_config(path)
            root=state_directory(path,config);protect_directory(root)
            oauth=OAuthClient(config,TokenVault(root/'tokens.dpapi'))
            oauth.login()
        print('Signed in. Run doctor to inspect readiness, then run to start responding.')
        return 0
    if args.command=='doctor':
        root=state_directory(path,config);protect_directory(root)
        oauth=OAuthClient(config,TokenVault(root/'tokens.dpapi'))
        doctor(config,oauth,Knowledge(config),LocalAI(config),build_graph(config,root,oauth));return 0
    if args.command=='search':
        knowledge=Knowledge(config)
        found=knowledge.search(args.question)
        print(json.dumps({'sources':[{'id':s.id,'title':s.title,'url':s.url,'origin':s.origin} for s in found],
                          'availability':knowledge.status()},indent=2));return 0
    if args.command=='install-startup':install_startup(path);return 0
    if args.command=='status':
        status = cli_status(state_directory(path, config), path)
        print(json.dumps(status, indent=2) if status is not None else 'No worker cycle recorded yet.')
        return 0
    with InstanceLock(path.parent/'worker.lock'):
        # Settings use this same global lock. Auth, history and callback state
        # must all derive from the registration read after acquiring it.
        config=load_config(path)
        if args.draft:config['send_mode']='draft'
        if delivery_mode(config)=='manual' and not config['webhook']['public_url']:
            raise ValueError('Configure an HTTPS webhook connection before starting automatic replies')
        root=state_directory(path,config);protect_directory(root)
        oauth=OAuthClient(config,TokenVault(root/'tokens.dpapi'))
        action_state=root/'actions'
        store=Store(root/'delivery.sqlite3')
        try:
            execution=store.initialize_execution_state(action_state)
            if execution['availability']=='complete':
                from teams_assistant.work_actions import recover_owned_checks
                recovery=recover_owned_checks(action_state)
                if recovery.get('pending',0):raise ValueError('A prior isolated check still needs cleanup before replies can resume.')
            knowledge=Knowledge(config,action_state=action_state);ai=LocalAI(config)
            return run_worker(config,root,oauth,knowledge,ai,store,once=args.once,config_path=path)
        finally:
            store.close()
    return 0


if __name__=='__main__':
    raise SystemExit(main())
