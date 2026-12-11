"""Desktop controller: bounded private reads and fixed child commands on one background queue (no Tk, no model,
no Graph request). Only children launched by this controller can be stopped.
"""
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from . import org_profile
from .state import StateError
from .profiles import registration_key, state_directory
from .recovery import fresh_heartbeat, report_timestamp as _timestamp
from .desktop_presence import read_authentication
from .desktop_diagnostics import PHASE_LABELS, phase_label, read_diagnostics, read_history, safe_text
from .native_watch import latest_alarm
from .behavior import reply_behavior as normalized_reply_behavior
from .behavior_settings import behavior_revision, merge_behavior_settings
from .behavior_updates import atomic_write_config, config_edit_lock, read_config_snapshot, save_reply_behavior
from .membership import MembershipPolicy
from .desktop_learning import LEARNING_COMMANDS, forget_notes, learning_command, review_notes
from .desktop_supervisor import CLI, ROOT, _windows_worker, clear_owner_pause, control, stop_worker, supervise
from .characters import character_code
from .desktop_files import read_file_access


def read_channel_access(config,state_dir):
    """Only inspect cached grants; missing optional consent never signs chat out."""
    from .graph import ApiError,GraphClient,OAuthClient,TokenVault,CHANNEL_SCOPES
    try:
        from .channels import GraphRouter
        root=Path(state_dir)
        base=GraphClient(OAuthClient(config,TokenVault(root/'tokens.dpapi')))
        optional=GraphClient(OAuthClient({**config,'graph_scopes':sorted(CHANNEL_SCOPES)},
            TokenVault(root/'channel-tokens.dpapi')))
        return GraphRouter(base,optional).channel_access_status()
    except (ApiError,OSError,ValueError,TypeError):
        return {'state':'permission_required','missing_scopes':sorted(CHANNEL_SCOPES),
                'reason':'Optional channel sign-in is unavailable.'}


def channel_access_message(status,coverage=None):
    state=status.get('state') if isinstance(status,dict) else None
    if state=='ready':
        coverage=coverage if isinstance(coverage,dict) else {}
        count=coverage.get('eligible_channels')
        text='Channel access is saved for this Teams account.'
        if type(count) is int and 0<=count<=1000:text+=f' {count} approved work channels discovered.'
        if coverage.get('state')=='disabled':text+=' Automatic discovery is off in Reply behavior.'
        elif coverage.get('state') in ('permission_required','wrong_account'):
            text+=' Channel discovery still needs Microsoft approval or the matching account.'
        elif coverage.get('limited') is True:text+=' The discovery limit was reached; coverage is incomplete.'
        elif coverage.get('state') in ('partial','unavailable'):text+=' Some channel discovery is unavailable; coverage is incomplete.'
        if isinstance(coverage.get('blocked_channels'),int) and coverage['blocked_channels']>0:
            text+=' Channels with unapproved participants are excluded.'
        return text
    if state=='wrong_account':
        return 'Channel access is signed in with a different account. Choose the same account used for Teams chat; chat replies can continue.'
    return 'Channel mentions need additional Microsoft permissions. Enable channel access and complete any administrator approval. Direct messages, group chats and meeting chats keep working.'


def _json(path):
    if path.stat().st_size > 131072:
        raise ValueError('Private configuration is too large')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Invalid private configuration')
    return value


def validated_settings(config, provider, send_mode, public_url, port, *, client_id=None, tenant_id=None,
                       mode=None, reduced_motion=None, reply_behavior=None, companion_style=None):
    if provider not in ('auto', 'codex', 'claude') or send_mode not in ('auto', 'draft'):
        raise ValueError('Choose one of the listed AI providers and reply modes.')
    if isinstance(port, bool):
        raise ValueError('Use a whole-number local port.')
    try:
        port = int(str(port))
    except (TypeError, ValueError):
        raise ValueError('Use a whole-number local port.') from None
    candidate = dict(config)
    candidate.update(provider=provider, send_mode=send_mode)
    if reply_behavior is not None:
        candidate = merge_behavior_settings(candidate, reply_behavior)   # Settings off the form keep their values.
    else:
        normalized_reply_behavior(candidate)
    if client_id is not None or tenant_id is not None:
        try:
            new_client = str(uuid.UUID(str(client_id).strip()))
            new_tenant = str(uuid.UUID(str(tenant_id).strip()))
        except (ValueError, TypeError, AttributeError):
            raise ValueError('Enter valid Application (client) and Directory (tenant) IDs from Microsoft Entra.') from None
        old_key = registration_key(config)
        candidate.update(client_id=new_client, tenant_id=new_tenant)
        if registration_key(candidate) != old_key:
            candidate.setdefault('legacy_registration', old_key)
    if reduced_motion is not None:
        if not isinstance(reduced_motion, bool):
            raise ValueError('Reduced motion must be on or off.')
        candidate['reduced_motion'] = reduced_motion
    previous = config.get('webhook', {})
    if not isinstance(previous, dict):
        raise ValueError('Existing connection settings are invalid. Correct the private configuration first.')
    candidate['webhook'] = {**previous, 'public_url': str(public_url).strip(), 'port': port}
    if mode is not None:
        candidate['webhook']['mode'] = mode
    if companion_style is not None:
        candidate['companion_style'] = character_code(companion_style, strict=True)
    from .webhooks import validate_webhook, delivery_mode
    delivery_mode(candidate)
    normalized = validate_webhook(candidate)
    candidate['webhook'] = {**candidate['webhook'], **normalized}
    try:
        MembershipPolicy(candidate)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError('These Microsoft settings conflict with the approved tenant rules. Keep the current directory or update those rules before saving.') from None
    return candidate


def save_settings(path, provider, send_mode, public_url, port, **options):
    """Read fresh before writing: preserve accounts, repositories and unknown keys."""
    path = Path(path)
    with config_edit_lock(path):
        before, config = read_config_snapshot(path)
        candidate = validated_settings(config, provider, send_mode, public_url, port, **options)
        if 'legacy_registration' in candidate:
            state_directory(path, candidate)
        atomic_write_config(path, candidate, expected_bytes=before)
    return candidate


def worker_report(status, owned_pid, started, now, is_worker):
    """The status report that describes the worker this desktop started, or {}.

    A report from exactly that process is used. Just after a restart the reporting process can be a
    different worker for this same config (a relaunch); its report is used only when it was written
    after this start, is fresh (two minutes), names a known phase and is_worker(pid) confirms the
    process. A stale report from a previous worker still reads as waiting.
    """
    if not isinstance(status, dict):
        return {}
    if owned_pid is None or status.get('pid') == owned_pid:
        return status
    if (fresh_heartbeat(status.get('at'), started, now) and status.get('phase') in PHASE_LABELS
            and is_worker(status.get('pid'))):
        return status
    return {}


def summarize(config, status, now, worker_alive=False, worker_started=0):
    """A stale running flag is never evidence that a worker is active."""
    from .webhooks import validate_webhook, delivery_mode
    try:
        connection = validate_webhook(config)
        mode = delivery_mode(config)
        ready = mode == 'automatic' or bool(connection['public_url'])
    except (ValueError, KeyError, TypeError):
        ready = False
    fresh = fresh_heartbeat(status.get('at'), worker_started, now)
    connection = status.get('connection')
    connection = connection if isinstance(connection, dict) else {}
    if worker_alive and fresh:
        if (status.get('degraded') or status.get('state') == 'failed'
                or connection.get('state') in ('failed', 'degraded', 'stopped') or connection.get('error')):
            label, bubble = 'Needs attention', 'The connection needs attention. Open settings to check it.'
        elif status.get('running') and status.get('state') == 'listening' and connection.get('state') == 'running':
            label, bubble = 'Listening', 'I’m here. New messages and mentions will appear in History.'
        elif status.get('running') and status.get('state') == 'answering' and connection.get('state') == 'running':
            label, bubble = 'Working', 'I’m working on a message. You can follow my progress in History.'
        elif status.get('state') == 'stopped' or status.get('running') is False:
            label, bubble = 'Stopped', 'Replies are paused. The worker is finishing its shutdown.'
        else:
            label, bubble = 'Starting', 'I’m connecting. I’ll show Listening after the worker checks in.'
    elif worker_alive:
        if worker_started and now-worker_started > 120:
            label, bubble = 'No recent update', 'The worker is running but hasn’t checked in recently. Replies may be delayed.'
        else:
            label, bubble = 'Starting', 'I’m connecting. I’ll show Listening after the worker checks in.'
    elif not ready:
        label, bubble = 'Connection required', 'I’m ready here. Connect a public HTTPS relay in Settings to receive Teams messages.'
    else:
        label, bubble = ('Ready to connect', 'Replies are paused. Start will create a temporary secure relay.') if mode == 'automatic' else (
            'Stopped', 'Replies are paused. Choose Start when you’re ready.')
    return dict(label=label, bubble=bubble, can_start=ready and not worker_alive,
                ready=ready, active=worker_alive, fresh=fresh)


def companion_style(config):
    return character_code(config.get('companion_style', '3d'))


class DesktopController:
    def __init__(self, config_path, clock=time.time, popen=subprocess.Popen, auth_reader=read_authentication,
                 channel_reader=read_channel_access, install_organization=False):
        self.path = Path(config_path).expanduser().resolve()
        # Only the companion process (main) owns the process-wide organization profile.
        self.install_organization = install_organization
        self.clock = clock
        self.popen = popen
        self.auth_reader = auth_reader
        self.channel_reader = channel_reader
        self.worker = None
        self.login = None
        self.login_kind = None
        self.channel_login_completed_at = 0
        self.started = 0
        self.log_handles = []
        self.child_logs = []
        self.last_error = ''
        self.provider_checked = -float('inf')
        self.provider_note = 'Checking installed local providers…'

    def _config(self):
        config = _json(self.path)
        if self.install_organization:
            # The companion validates settings (and their secret checks) under the configured organization profile; a
            # malformed profile leaves nothing organization-specific installed and the worker reports the field.
            try:
                org_profile.install_from_config(config)
            except org_profile.OrganizationProfileError:
                org_profile.install(org_profile.EMPTY)
        return config

    def snapshot(self):
        self._close_logs()
        config = self._config()
        if self.login is not None and self.login.poll() is not None:
            if self.login_kind=='channels' and self.login.returncode==0:
                self.channel_login_completed_at=self.clock()
            self.last_error = ('' if self.login.returncode == 0 else
                'Channel access setup did not finish. Complete any administrator approval, then try again. Chat replies can continue.'
                if self.login_kind=='channels' else 'Sign-in did not finish. Please try again.')
            self.login = None
            self.login_kind = None
        from .webhooks import validate_webhook, delivery_mode
        try:
            connection = validate_webhook(config)
            relay_mode = delivery_mode(config)
        except (ValueError, TypeError):
            connection = {'public_url': '', 'port': 8791}
            relay_mode = 'manual'
        if self.clock() - self.provider_checked >= 60:
            from .provider import LocalAI, ProviderError
            try:
                # Idle refresh: never start a Codex credit probe every minute.
                providers = LocalAI(config).status(probe_credit=False)
                names = ', '.join(name.title() for name in providers['installed']) or 'None found'
                self.provider_note = 'Installed: ' + names + '. Provider sign-in is checked when answering; auto picks a provider with available credit (Codex when both are usable).'
            except (OSError, ValueError, ProviderError):
                self.provider_note = 'Could not inspect local providers. Check the existing Codex or Claude installation.'
            self.provider_checked = self.clock()
        state_dir = state_directory(self.path, config)
        authentication = self.auth_reader(config, state_dir)
        channel_access = self.channel_reader(config,state_dir)
        try:
            status = _json(state_dir / 'status.json')
        except (OSError, ValueError):
            status = {}
        owned = self.worker is not None and self.worker.poll() is None
        other_started = None if owned else _windows_worker(status.get('pid'), self.path)
        verified_status = worker_report(status, self.worker.pid if owned else None, self.started, self.clock(),
                                        lambda pid: self._confirmed_worker(pid))
        view = summarize(config, verified_status, self.clock(), owned or other_started is not None,
                         self.started if owned else (other_started or 0))
        runtime_access=verified_status.get('channel_access')
        if (view['active'] and view['fresh'] and isinstance(runtime_access,dict)
                and runtime_access.get('state') in ('permission_required','wrong_account')
                and _timestamp(verified_status.get('at'))>self.channel_login_completed_at):
            channel_access=runtime_access
        view.update(owned=owned, history=read_history(state_dir / 'delivery.sqlite3'), native_alarm=latest_alarm(state_dir / 'actions'),
                    settings={'provider': config.get('provider') if config.get('provider') in ('auto', 'codex', 'claude') else 'auto',
                              'send_mode': config.get('send_mode') if config.get('send_mode') in ('auto', 'draft') else 'auto',
                              'client_id': config.get('client_id', ''), 'tenant_id': config.get('tenant_id', ''),
                              'mode': relay_mode, 'reduced_motion': config.get('reduced_motion', False) is True,
                              'companion_style': companion_style(config),
                              'reply_behavior': normalized_reply_behavior(config),
                              **connection},
                    work_folders_fallback=[item['root'] for item in config.get('repositories', [])
                        if isinstance(item, dict) and isinstance(item.get('root'), str)],
                    provider_note=self.provider_note,
                    signed_in=authentication.get('signed_in') is True,
                    channel_access=channel_access,
                    channel_discovery=verified_status.get('channel_discovery',{}),
                    interactive_login_required=authentication.get('interactive_login_required') is True,
                    error=self.last_error)
        view['behavior_revision'] = behavior_revision(config)
        view['behavior_registration'] = registration_key(config)
        view['applied_behavior_revision'] = (verified_status.get('applied_behavior_revision')
            if view['active'] and view['fresh'] else None)
        view['behavior_reload_error'] = (safe_text(verified_status.get('behavior_reload_error'), 300)
            if view['active'] and view['fresh'] else '')
        supervise(self, view, status, other_started)   # Restart only a worker that stopped after it was running.
        view['login_active'] = self.login is not None
        view['channel_login_active'] = self.login is not None and self.login_kind=='channels'
        view['files_login_active'] = self.login is not None and self.login_kind=='files'
        view['file_access'] = read_file_access(config, state_dir)   # Owner-only 'needs approval' state.
        view['diagnostics'] = read_diagnostics(state_dir, verified_status, self.clock(), view['active'], relay_mode)
        view['diagnostics']+='\n\nChannel access\n'+channel_access_message(channel_access,view['channel_discovery'])
        view['connection_phase'] = phase_label(verified_status) if view['active'] else 'Replies paused'
        view['connection_busy'] = bool(view['active'] and verified_status.get('phase') in (
            'starting', 'sign_in', 'receiver', 'relay', 'subscriptions', 'answering',
            'disconnected', 'reconnecting', 'recovering'))
        view['connection_failed'] = bool(view['active'] and view['fresh'] and (
            verified_status.get('phase') in ('failed', 'auth_required', 'authentication_required')
            or verified_status.get('state') == 'failed'))
        return view

    def _confirmed_worker(self, pid):
        """A live worker process for this config (checked once per pid; the check is a process query)."""
        cache = self.__dict__.setdefault('_worker_checks', {})
        if pid not in cache:
            if len(cache) > 16:
                cache.clear()
            cache[pid] = _windows_worker(pid, self.path) is not None
        return cache[pid]

    def _spawn(self, command, stem, *arguments):
        from .logs import ChildLogs
        pythonw = Path(sys.executable).with_name('pythonw.exe')
        executable = str(pythonw) if pythonw.exists() else sys.executable
        logs = ChildLogs(self.path.parent, stem)
        process = None
        try:
            process = self.popen([executable, str(CLI), '--config', str(self.path), command, *arguments],
                                 cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                 stdout=logs.writes[0], stderr=logs.writes[1],
                                 **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))
            logs.start()
        except BaseException:
            try:
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
            finally:
                logs.close()
            raise
        self.child_logs.append((process, logs))
        return process

    def start(self):
        if not self.snapshot()['can_start'] or self.worker is not None and self.worker.poll() is None:
            raise ValueError('Connect an HTTPS relay first, or wait for the running worker.')
        self.started = self.clock()
        self.worker = self._spawn('run', 'worker-desktop')
        self.last_error = ''
        clear_owner_pause(self)   # Only the owner's Start clears a remembered Pause; supervisor restarts never do.

    def stop(self):
        stop_worker(self)   # Popen retains this exact process handle: no PID lookup or broad kill.

    def sign_in(self):
        view = self.snapshot()
        if view['active'] or self.worker is not None and self.worker.poll() is None:
            raise ValueError('Pause the app-owned worker before signing in. An existing worker must be stopped by its owner.')
        if view['signed_in'] and not view['interactive_login_required']:
            return
        self._login()

    def reconnect(self):
        if self.snapshot()['active']:
            raise ValueError('Pause replies before reconnecting Microsoft.')
        self._login()

    def _login(self):
        if self.login is None or self.login.poll() is not None:
            self.login = self._spawn('login', 'login-desktop')
            self.login_kind = 'chat'

    def channel_sign_in(self):
        view=self.snapshot()
        if self.login is not None and self.login.poll() is None:return
        if not view['signed_in']:
            raise ValueError('Sign in to Teams chat first, then enable channel access.')
        if view['channel_access'].get('state')=='ready':return
        # Separate vault and auth lock: the existing chat worker stays running.
        self.login=self._spawn('login','login-channels','--channels')
        self.login_kind='channels'

    def save(self, values):
        if self.snapshot()['active'] or (self.login is not None and self.login.poll() is None):
            raise ValueError('Pause the app-owned worker before changing settings. Existing workers keep their original settings.')
        from .state import InstanceLock
        before = self._config()
        try:
            with InstanceLock(self.path.parent / 'worker.lock'):
                saved = save_settings(self.path, values['provider'], values['send_mode'], values['public_url'], values['port'],
                    **{key: values[key] for key in ('client_id','tenant_id','mode','reduced_motion','reply_behavior','companion_style') if key in values})
        except StateError:
            raise ValueError('Replies or Microsoft sign-in are active. Pause them before saving settings.') from None
        changed = registration_key(before) != registration_key(saved)
        self.last_error = 'Microsoft registration changed. Sign in again before starting replies.' if changed else ''
        return saved

    def save_behavior(self, preferences, *, expected_registration=None, expected_revision=None):
        if self.login is not None and self.login.poll() is None and self.login_kind!='channels':
            raise ValueError('Wait for Microsoft sign-in to finish before saving reply behavior.')
        return save_reply_behavior(self.path, preferences, expected_registration=expected_registration,
                                   expected_revision=expected_revision)

    def save_character(self, code):
        """Cosmetic-only save: preserve live worker, identities and reply drafts."""
        code = character_code(code, strict=True)
        with config_edit_lock(self.path):
            raw, current = read_config_snapshot(self.path)
            candidate = {**current, 'companion_style': code}
            atomic_write_config(self.path, candidate, expected_bytes=raw)
        return candidate

    def review_learning(self):
        return review_notes(self)

    def forget_learning(self):
        forget_notes(self)

    def close(self):
        self.stop()
        if self.login is not None and self.login.poll() is None:
            self.login.terminate()
            try:
                self.login.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.login.kill()
                self.login.wait(timeout=5)
        self._close_logs()

    def _close_logs(self):
        retained = []
        for process, logs in self.child_logs:
            if process.poll() is None:
                retained.append((process, logs))
            else:
                logs.close()
        self.child_logs = retained
        # Compatibility with controller instances created before log ownership.
        for handle in self.log_handles:
            handle.close()
        self.log_handles = []


class ControllerQueue:
    """One background executor; GUI never blocks on disk/process discovery."""
    def __init__(self, controller):
        self.controller = controller
        self.requests = queue.Queue(maxsize=8)
        self.results = queue.Queue(maxsize=8)
        self.closed = False
        self.thread = threading.Thread(target=self._run, name='teams-desktop-io', daemon=True)
        self.thread.start()

    def submit(self, command='snapshot', payload=None):
        if self.closed:
            return False
        try:
            self.requests.put_nowait((command, payload))
            return True
        except queue.Full:
            return False

    def _run(self):
        while True:
            command, payload = self.requests.get()
            try:
                if command == 'quit':
                    self.controller.close()
                    self.results.put(('quit', None))
                    return
                if command == 'save':
                    saved = self.controller.save(payload)
                    if payload.get('_behavior_signature') is not None:
                        self.results.put(('behavior_saved', {'signature': payload['_behavior_signature'],
                            'revision': behavior_revision(saved), 'registration': registration_key(saved),
                            'preferences': normalized_reply_behavior(saved)}))
                elif command == 'save_behavior':
                    saved = self.controller.save_behavior(payload['preferences'],
                        expected_registration=payload['expected_registration'],
                        expected_revision=payload['expected_revision'])
                    self.results.put(('behavior_saved', {'signature': payload['signature'],
                        'revision': behavior_revision(saved), 'registration': registration_key(saved),
                        'preferences': normalized_reply_behavior(saved)}))
                elif command == 'save_character':
                    self.controller.save_character(payload)
                elif command in LEARNING_COMMANDS:
                    self.results.put(('learning_review', learning_command(self.controller, command, payload)))
                elif command != 'snapshot':
                    control(self.controller, command)
                self.results.put(('snapshot', self.controller.snapshot()))
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                detail = str(error) if isinstance(error, ValueError) else ''
                self.results.put(('behavior_error' if command == 'save_behavior' else 'settings_error' if command == 'save' else 'error',
                    safe_text(detail, 300) or 'Could not complete that step. Check the connection, sign-in and private configuration.'))
