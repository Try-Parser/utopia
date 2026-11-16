"""Native desktop companion; importing this module does not require a display.

All Tk operations run on the main thread. The controller owns bounded private
filesystem reads and fixed child commands on one background queue, never a model
or Graph request. Only children launched by this controller can be stopped.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import math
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
from .desktop_visuals import (BUBBLE_GAP, BUBBLE_MAX_WIDTH, PANEL_MIN_SIZE, SCREEN_MARGIN, SpeechBalloon, TRANSPARENT,
                              layout_scene, motion_frame, panel_layout)
from .desktop_presence import CompanionPresence, PointerGesture, read_authentication
from .desktop_diagnostics import PHASE_LABELS, phase_label, read_diagnostics, retry_reason, retry_time, safe_text
from .native_watch import latest_alarm
from .behavior import reply_behavior as normalized_reply_behavior
from .behavior_settings import behavior_revision, behavior_save_enabled
from .behavior_updates import atomic_write_config, config_edit_lock, read_config_snapshot, save_reply_behavior
from .membership import MembershipPolicy
from .desktop_interaction import PanelWheelRouter, history_position, restore_history_position
from .win32_types import MonitorInfo, MONITOR_INFO_POINTER, Point
from .characters import character_code, character_picker, load_pose, POSES


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / 'scripts' / 'teams_reply.py'
ASSET = ROOT / 'apps' / 'teams-assistant' / 'assets' / 'chibi.png'
LOGO = ASSET.with_name('logo.png')
ICON = ASSET.with_name('logo.ico')
APP_USER_MODEL_ID = 'Utopia.TeamsChibiAssistant'
STATES = {
    'queued': 'Waiting', 'generating': 'Looking for an answer',
    'prepared': 'Ready to send', 'draft': 'Draft (not sent)', 'sending': 'Sending',
    'sent': 'Sent', 'uncertain': 'Delivery unknown — not resent',
    'ignored': 'Skipped', 'rejected': 'Not sent',
}


def private_root():
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'Utopia' / 'teams-assistant'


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


def chat_login_active(view):
    return bool(view.get('login_active') and not view.get('channel_login_active'))


def set_taskbar_identity():
    """Give Windows a fixed app identity before creating any companion windows."""
    if os.name != 'nt':
        return False
    import ctypes
    try:
        shell = ctypes.WinDLL('shell32', use_last_error=True)
        identify = shell.SetCurrentProcessExplicitAppUserModelID
        identify.argtypes = (ctypes.c_wchar_p,)
        identify.restype = ctypes.c_long
        return identify(APP_USER_MODEL_ID) == 0
    except (AttributeError, OSError):
        return False


def _json(path):
    if path.stat().st_size > 131072:
        raise ValueError('Private configuration is too large')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Invalid private configuration')
    return value


def display_sender(value):
    name = ' '.join(safe_text(value, 120).split())
    if not name or name == 'Private information withheld.':
        return ''
    try:
        uuid.UUID(name)
        return ''
    except (ValueError, AttributeError):
        return name


def read_history(path, limit=80):
    """Open SQLite in read-only mode, including WAL, without creating any file."""
    path = Path(path)
    if not path.is_file():
        return []
    limit = max(1, min(int(limit), 100))
    uri = path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
        db.execute('PRAGMA query_only=ON')
        has_progress = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='progress'").fetchone()
        progress_column = 'p.state' if has_progress else 'NULL'
        progress_join = ' LEFT JOIN progress p ON p.message_key=m.key' if has_progress else ''
        columns = {row[1] for row in db.execute('PRAGMA table_info(messages)')}
        sender_column = 'substr(m.sender_name,1,120)' if 'sender_name' in columns else 'NULL'
        action_column = 'm.action' if 'action' in columns else "'reply'"
        reaction_column = 'm.reaction' if 'reaction' in columns else "''"
        attempts_column = 'm.attempts' if 'attempts' in columns else '0'
        error_column = 'substr(m.last_error,1,200)' if 'last_error' in columns else 'NULL'
        retry_column = 'm.next_attempt' if 'next_attempt' in columns else 'NULL'
        # substr bounds data transferred even for an unexpectedly oversized row.
        rows = db.execute('''SELECT m.key,substr(m.question,1,6000),substr(m.reply,1,10000),
                             m.state,substr(m.created,1,40),substr(m.provider,1,30),''' + progress_column + ',' + sender_column +
                          ',' + action_column + ',' + reaction_column + ',' + attempts_column + ',' + error_column +
                          ',' + retry_column + ' FROM messages m' + progress_join +
                          ' ORDER BY m.created DESC,m.key DESC LIMIT ?', (limit,)).fetchall()
    history = []
    for r in rows:
        row = dict(key=r[0], question=safe_text(r[1]), reply=safe_text(r[2], 10000), raw_state=r[3], progress_state=r[6],
                   created=r[4], provider=r[5] or '', sender_name=display_sender(r[7]),
                   action=r[8] if r[8] in ('reply','react') else 'reply', reaction=safe_text(r[9], 16),
                   attempts=r[10] if type(r[10]) is int and r[10] > 0 else 0, last_error=safe_text(r[11], 200),
                   next_attempt=r[12] if type(r[12]) in (int, float) and math.isfinite(r[12]) and r[12] > 0 else None)
        row['state'] = ('Reacted' if r[3] == 'sent' and r[8] == 'react' else
                        'Progress delivery unknown / final held' if r[3] == 'prepared' and r[6] in ('sending', 'uncertain')
                        else 'Retrying' if retrying_generation(row)
                        else STATES['rejected'] + ' — ' + retry_reason(row['last_error']) if r[3] == 'rejected' and retry_reason(row['last_error'])
                        # Owner-only note: why a native run was not used (the coworker got a research answer instead).
                        else STATES.get(r[3], 'Unknown state') + ' — ' + row['last_error'] if (r[3] == 'sent' and row['last_error']
                                                                                              and row['last_error'].startswith('Native '))
                        else STATES.get(r[3], 'Unknown state'))
        history.append(row)
    return history


def native_alarm_notification(alarm):
    """Owner alert for a guarded native run that changed protected state; the reply was held."""
    if alarm.get('held') is False:
        names = ', '.join(Path(path).name for path in alarm.get('paths', [])[:5]) or 'saved memory'
        return ('Saved memory changed during a local agent run: ' + names + '. The assistant will not use these notes; '
                'your own sessions still load them, so please review them.')
    kinds = ', '.join(kind.replace('_', ' ') for kind in alarm.get('kinds', [])[:4]) or 'protected state changed'
    return 'Local agent safety alarm: ' + kinds + '. Its reply was held for your review; see the native audit.'


def retrying_generation(row):
    """A queued row that already failed generation, as opposed to a first attempt."""
    return row.get('raw_state') == 'queued' and (row.get('attempts') or 0) > 0 and bool(row.get('last_error'))


def active_history_row(history):
    for row in history:
        held = row['raw_state'] == 'prepared' and row.get('progress_state') in ('sending', 'uncertain')
        if not held and row['raw_state'] in ('queued', 'generating', 'prepared', 'sending'):
            return row
    return None


def message_notification(row, send_mode='auto'):
    """Describe durable/local work state without claiming an unsent reply succeeded."""
    name = display_sender(row.get('sender_name'))
    state = row['raw_state']
    person = ' to '+name if name else ''
    if row.get('action') == 'react':
        if state == 'sent':
            return ('I reacted to '+name+'’s message.' if name else 'A reaction was added.')
        if state == 'prepared': return 'A reaction'+person+' is ready.'
        if state == 'sending': return 'I’m adding a reaction'+person+'.'
    if retrying_generation(row):
        reason, at = retry_reason(row.get('last_error')), retry_time(row.get('next_attempt'))
        return ('I couldn’t answer '+(name or 'this message')+' yet'+(': '+reason if reason else '')+'.'
                +(' Retrying at '+at+'.' if at else ' I’ll retry automatically.'))
    if state == 'queued':
        return ('Hey, '+name+' messaged you.' if name else 'A new message arrived.')+' It’s waiting to be checked.'
    if state == 'generating':
        activity = 'I’m checking it and preparing a draft.' if send_mode == 'draft' else 'I’m checking it and will reply.'
        return ('Hey, '+name+' messaged you.' if name else 'A new message arrived.')+' '+activity
    if state == 'prepared' and row.get('progress_state') in ('sending', 'uncertain'):
        return 'A progress message has an unknown delivery result. The final reply is held. See History.'
    if state == 'prepared':
        return 'A reply'+person+' is ready and waiting to send.'
    if state == 'sending':
        return 'I’m sending a reply'+person+'.'
    if state == 'sent':
        return ('I replied to '+name+'.' if name else 'A reply was sent.')+' Open History to read the conversation.'
    if state == 'uncertain':
        return 'A reply'+person+' has an unknown delivery result. I won’t resend it blindly. See History.'
    if state == 'rejected':
        # Owner-only: a withheld or rejected message never leaves the coworker in silence without the owner knowing.
        reason = retry_reason(row.get('last_error'))
        return ('I didn’t reply to '+(name or 'a message')+(': '+reason if reason else '')+'. Nothing was sent. See History.')
    return None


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
        candidate['reply_behavior'] = reply_behavior
    behavior = normalized_reply_behavior(candidate)
    if reply_behavior is not None:
        candidate['reply_behavior'] = behavior
        candidate['reply_behavior_revision'] = behavior_revision(candidate)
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


class BehaviorDraft:
    """Keep the submitted baseline separate from edits made during a save."""
    def __init__(self):
        self.baseline = self.revision = self.registration = None
        self.submitted = None
        self.error = ''

    @property
    def saving(self):
        return self.submitted is not None

    def dirty(self, signature):
        return self.baseline is not None and signature != self.baseline

    def load(self, signature, revision, registration):
        self.baseline, self.revision, self.registration = signature, revision, registration
        self.submitted, self.error = None, ''

    def begin(self, signature):
        self.submitted, self.error = signature, ''

    def saved(self, signature, revision, registration):
        self.load(signature, revision, registration)

    def failed(self, message):
        self.submitted, self.error = None, message


def _timestamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.timestamp() if result.tzinfo else 0
    except (ValueError, TypeError, OverflowError):
        return 0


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
    at = _timestamp(status.get('at'))
    if (at >= started and -5 <= now-at <= 120 and status.get('phase') in PHASE_LABELS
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
    at = _timestamp(status.get('at'))
    fresh = at >= worker_started and -5 <= now - at <= 120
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


def clamp_position(x, y, width, height, workarea):
    left, top, right, bottom = workarea
    return (max(left, min(int(x), max(left, right - width))),
            max(top, min(int(y), max(top, bottom - height))))


def clamp_visual_position(x, y, bounds, workarea):
    """Keep visible character pixels on-screen while allowing transparent padding off-screen."""
    left, top, right, bottom = workarea
    ink_left, ink_top, ink_right, ink_bottom = bounds
    minimum_x, minimum_y = math.ceil(left-ink_left), math.ceil(top-ink_top)
    maximum_x, maximum_y = math.floor(right-ink_right), math.floor(bottom-ink_bottom)
    return (max(minimum_x, min(int(x), max(minimum_x, maximum_x))),
            max(minimum_y, min(int(y), max(minimum_y, maximum_y))))


def initial_character_position(bounds, workarea):
    """Align visible art, including its motion allowance, above the taskbar."""
    return clamp_visual_position(workarea[2]-bounds[2], workarea[3]-bounds[3], bounds, workarea)


def companion_style(config):
    return character_code(config.get('companion_style', '3d'))


def load_character_images(tk, style, scale):
    images, assets, loaded = {}, {}, {}
    for pose in POSES:
        try:
            image, asset = load_pose(tk, character_code(style), pose,
                                     (218 if style == 'classic' else 238)*scale, originals=loaded)
            images[pose] = clean_character_photo(image)
            assets[pose] = asset
        except (OSError, ValueError, tk.TclError):
            pass
    if 'idle' not in images:
        try:
            image, asset = load_pose(tk, 'classic', 'idle', 218*scale)
            images['idle'], assets['idle'] = clean_character_photo(image), asset
        except (OSError, ValueError, tk.TclError):
            if images:
                images['idle'] = next(iter(images.values()))
                assets['idle'] = next(iter(assets.values()))
    measured = {}
    bounds = {}
    for pose, image in images.items():
        if str(image) not in measured: measured[str(image)] = photo_visible_bounds(image)
        bounds[pose] = measured[str(image)]
    return images, assets, bounds


def photo_visible_bounds(image):
    """Find nontransparent image edges once at load; no image mutation or dependency."""
    width, height = image.width(), image.height()
    top = next((y for y in range(height) if any(not image.transparency_get(x, y) for x in range(width))), None)
    if top is None:
        return (0, 0, width, height)
    bottom = next(y for y in range(height-1, top-1, -1)
                  if any(not image.transparency_get(x, y) for x in range(width)))+1
    left = next(x for x in range(width)
                if any(not image.transparency_get(x, y) for y in range(top, bottom)))
    right = next(x for x in range(width-1, left-1, -1)
                 if any(not image.transparency_get(x, y) for y in range(top, bottom)))+1
    return left, top, right, bottom


def clean_character_photo(image):
    """Hide tiny disconnected PNG residue at display size, leaving body pixels intact.

    Windows color-key transparency exposes faint alpha islands as dark dots.
    Eight-way connectivity preserves diagonal hair strands; only islands of at
    most four pixels are hidden, and the largest component is always retained.
    This runs once per pose, before bounds measurement, never per animation tick.
    """
    width, height = image.width(), image.height()
    remaining = {(x, y) for y in range(height) for x in range(width)
                 if not image.transparency_get(x, y)}
    components = []
    while remaining:
        first = remaining.pop()
        component, pending = [first], [first]
        while pending:
            x, y = pending.pop()
            for dx, dy in ((-1,-1),(0,-1),(1,-1),(-1,0),(1,0),(-1,1),(0,1),(1,1)):
                neighbor = (x+dx, y+dy)
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    component.append(neighbor)
                    pending.append(neighbor)
        components.append(component)
    main = max(components, key=len, default=None)
    for component in components:
        if component is not main and len(component) <= 4:
            for x, y in component:
                image.transparency_set(x, y, True)
    return image


def inset(area, margin):
    """A work area shrunk by a margin on every side (never inverted)."""
    left, top, right, bottom = area
    return (left+margin, top+margin, max(left+margin, right-margin), max(top+margin, bottom-margin))


def double_click_interval():
    """Respect the desktop's click timing before treating a click as a poke."""
    if os.name == 'nt':
        import ctypes
        try:
            user = ctypes.WinDLL('user32', use_last_error=True)
            user.GetDoubleClickTime.argtypes = ()
            user.GetDoubleClickTime.restype = ctypes.c_uint
            interval = int(user.GetDoubleClickTime())
            if interval:
                return interval
        except (AttributeError, OSError):
            pass
    return 500


def monitor_workarea(x, y, fallback):
    if os.name != 'nt':
        return fallback
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.MonitorFromPoint.argtypes = (Point, wintypes.DWORD)
    user.MonitorFromPoint.restype = wintypes.HANDLE
    user.GetMonitorInfoW.argtypes = (wintypes.HANDLE, MONITOR_INFO_POINTER)
    user.GetMonitorInfoW.restype = wintypes.BOOL
    monitor = user.MonitorFromPoint(Point(int(x), int(y)), 2)
    info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
    if monitor and user.GetMonitorInfoW(monitor, ctypes.byref(info)):
        rect = info.work
        return rect.left, rect.top, rect.right, rect.bottom
    return fallback


def _windows_worker(pid, config_path):
    """Inspect a status-provided PID, never enumerate/terminate unrelated tasks."""
    if os.name != 'nt' or isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid < 2**31:
        return None
    command = ('$p=Get-CimInstance Win32_Process -Filter "ProcessId=' + str(pid) +
               '"; if($p){$p | Select-Object ProcessId,CommandLine,CreationDate | ConvertTo-Json -Compress}')
    result = subprocess.run(['powershell.exe', '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', command],
                            capture_output=True, text=True, timeout=5,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or len(result.stdout) > 8192:
        return None
    try:
        process = json.loads(result.stdout)
        import ctypes
        from ctypes import wintypes
        shell = ctypes.WinDLL('shell32', use_last_error=True)
        shell.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
        shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel.LocalFree.restype = ctypes.c_void_p
        count = ctypes.c_int()
        argv = shell.CommandLineToArgvW(process['CommandLine'], ctypes.byref(count))
        if not argv:
            return None
        try:
            values = [argv[i] for i in range(count.value)]
        finally:
            kernel.LocalFree(argv)
        if len(values) != 5 or Path(values[0]).name.casefold() not in ('python.exe', 'pythonw.exe'):
            return None
        if Path(values[1]).resolve() != CLI.resolve() or values[2:] != ['--config', str(config_path), 'run']:
            return None
        created = process['CreationDate']
        # Windows PowerShell serializes CIM datetimes as /Date(milliseconds)/.
        if isinstance(created, str) and created.startswith('/Date('):
            started = int(created[6:].split(')')[0].split('+')[0]) / 1000
        else:
            started = _timestamp(created)
        return started or None
    except (ValueError, KeyError, TypeError, OSError):
        return None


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
        if self.worker is not None and self.worker.poll() is not None:
            self._close_logs()
            if self.worker.returncode:
                view.update(label='Could not start', bubble='The worker stopped before it was ready. Check the connection and sign-in in Settings.')
        view['login_active'] = self.login is not None
        view['channel_login_active'] = self.login is not None and self.login_kind=='channels'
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
        if not self.snapshot()['can_start']:
            raise ValueError('Connect an HTTPS relay first, or wait for the running worker.')
        self.started = self.clock()
        self.worker = self._spawn('run', 'worker-desktop')
        self.last_error = ''

    def stop(self):
        if self.worker is not None and self.worker.poll() is None:
            # Popen retains this exact process handle: no PID lookup or broad kill.
            self.worker.terminate()
            try:
                self.worker.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.worker.kill()
                self.worker.wait(timeout=5)
        self.worker = None
        self._close_logs()

    def sign_in(self):
        view = self.snapshot()
        if view['active']:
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
        """Read private recall candidates on the existing controller queue."""
        from .state import Store
        path = state_directory(self.path, self._config()) / 'delivery.sqlite3'
        if not path.is_file():
            return []
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            store = Store.__new__(Store)
            store.db, store.clock = db, self.clock
            return store.learning_review()

    def forget_learning(self):
        """Only change the private recall cutoff; preserve live delivery state."""
        from .state import Store
        path = state_directory(self.path, self._config()) / 'delivery.sqlite3'
        if not path.is_file():
            return
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw',uri=True,timeout=2)) as db:
            db.row_factory = sqlite3.Row
            store = Store.__new__(Store)
            store.db, store.clock = db, self.clock
            store.forget_learning()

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
                elif command == 'review_learning':
                    self.results.put(('learning_review', self.controller.review_learning()))
                elif command == 'forget_learning':
                    self.controller.forget_learning()
                    self.results.put(('learning_review', self.controller.review_learning()))
                elif command != 'snapshot':
                    getattr(self.controller, command)()
                self.results.put(('snapshot', self.controller.snapshot()))
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                detail = str(error) if isinstance(error, ValueError) else ''
                self.results.put(('behavior_error' if command == 'save_behavior' else 'settings_error' if command == 'save' else 'error',
                    safe_text(detail, 300) or 'Could not complete that step. Check the connection, sign-in and private configuration.'))


class Companion:
    def __init__(self, root, controller, presence=None, clock=time.monotonic, resume_replies=False):
        # Tk stays on this thread; the background queue never touches widgets.
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk, self.root = tk, ttk, root
        root.minsize(1, 1)
        self.clock = clock
        self.presence = presence or CompanionPresence(clock=clock)
        self.queue = ControllerQueue(controller)
        self.events = queue.Queue()
        self.view = None
        self.drag = None
        self.hidden = False
        self.quitting = False
        self.pending = True
        self.resume_requested = bool(resume_replies)
        self.history_signature = None
        self.last_history_event = None
        self.history_seen = False
        self.settings_loaded = False
        self.behavior_loading = False
        self.behavior_draft = BehaviorDraft()
        self.panel = None
        self.setup_window = None
        self.diagnostics_signature = None
        self.activation_window = None
        self.activation_close_job = None
        self.activation_signature = None
        self.animation_job = self.presence_job = self.fade_job = self.poke_job = None
        self.hover_job = None
        self.alpha_renderer = None
        self.alpha_job = None
        self.alpha_assets = {}
        self.menu_posted = False
        self.animation_started = clock()
        self.notice_started = None
        self.reduced_motion = False
        self.suppress_poke_until = 0
        self.poke_delay = double_click_interval() + 40
        self.scale = max(1, min(root.winfo_fpixels('1i') / 96, 2))
        self.character_anchor = (121*self.scale, 157*self.scale)
        self.gesture = PointerGesture(threshold=6*self.scale)
        root.title('Teams companion')
        self.logo_image = None
        try:
            logo = tk.PhotoImage(file=str(LOGO))
            self.logo_image = logo.subsample(max(1, math.ceil(max(logo.width(), logo.height())/64)))
            root.iconphoto(True, self.logo_image)
        except tk.TclError:
            pass
        if os.name == 'nt':
            try:
                root.iconbitmap(default=str(ICON))
            except tk.TclError:
                pass  # Keep the PNG or system icon if ICO loading is unavailable.
        root.configure(bg=TRANSPARENT)
        root.overrideredirect(True)
        root.attributes('-topmost', True)
        if os.name == 'nt':
            root.wm_attributes('-transparentcolor', TRANSPARENT)
        root.protocol('WM_DELETE_WINDOW', self.hide)
        root.bind('<Escape>', lambda event: self.hide())
        root.bind('<Control-h>', lambda event: self.show_panel('History'))
        root.bind('<Control-comma>', lambda event: self.show_panel('Settings'))
        root.bind('<Shift-F10>', self._show_menu)
        root.bind('<Tab>', self._focus_more)
        root.bind('<Button-3>', self._show_menu)
        width, height = int(380*self.scale), int(280*self.scale)
        self.character = tk.Canvas(root, bg=TRANSPARENT, highlightthickness=0, bd=0,
                                   width=width, height=height)
        self.character.pack(fill='both', expand=True)
        try: initial_config = controller._config()
        except (OSError, ValueError): initial_config = {}
        self.companion_style = companion_style(initial_config)
        self.images, self.alpha_assets, self.image_bounds = load_character_images(tk, self.companion_style, self.scale)
        self.asset_missing = not self.images
        self.current_pose = 'idle'
        self.image = self.images.get('idle')
        if self.image:
            self.character_item = self.character.create_image(*self.character_anchor, image=self.image)
        else:
            self.character_item = self.character.create_text(*self.character_anchor,
                text='(•ᴗ•)', fill='#8b76bb', font=('Segoe UI', 36))
        self.busy_item = self.character.create_text(self.character_anchor[0], self.character_anchor[1]+111*self.scale,
            text='', fill='#695586', font=('Segoe UI', 12, 'bold'))
        self.character.bind('<ButtonPress-1>', self._drag_start)
        self.character.bind('<B1-Motion>', self._drag_move)
        self.character.bind('<ButtonRelease-1>', self._drag_release)
        self.character.bind('<Double-Button-1>', self._double_click)
        # Normal desktop presence is character-only. A small contextual badge
        # appears on hover/focus; status belongs in the temporary notification.
        self.history_button = None
        self.dock = None
        self.status = tk.Label(root, text='Loading')  # Internal status, never mapped.
        size = int(28*self.scale)
        self.more_button = tk.Canvas(root, name='more_options', width=size, height=size,
            bg=TRANSPARENT, highlightthickness=0, bd=0, takefocus=True, cursor='hand2')
        self.badge_outline = self.more_button.create_oval(1, 1, size-1, size-1,
            fill='#292b45', outline='#8b7cae', width=1)
        self.more_button.create_text(size/2, size/2-2*self.scale, text='⋯',
            fill='#ffffff', font=('Segoe UI', 13, 'bold'))
        self.more_button.bind('<Button-1>', self._show_menu)
        self.more_button.bind('<Return>', self._show_menu)
        self.more_button.bind('<space>', self._show_menu)
        self.more_button.bind('<Enter>', self._hover_enter)
        self.more_button.bind('<Leave>', self._hover_leave)
        self.more_button.bind('<FocusIn>', self._badge_focus_in)
        self.more_button.bind('<FocusOut>', self._badge_focus_out)
        self.character.bind('<Enter>', self._hover_changed)
        self.character.bind('<Motion>', self._hover_changed)
        self.character.bind('<Leave>', self._hover_leave)
        self.menu = tk.Menu(root, tearoff=False)
        self.menu.add_command(label='History    Ctrl+H', command=lambda: self.show_panel('History'))
        self.menu.add_command(label='Settings    Ctrl+,', command=lambda: self.show_panel('Settings'))
        self.menu.add_command(label='Hide    Esc', command=self.hide)
        self.menu.add_separator()
        self.menu.add_command(label='Quit', command=self.quit)
        self.menu.bind('<Unmap>', self._menu_closed)
        self.notification_window = tk.Toplevel(root)
        self.notification_window.withdraw()
        self.notification_window.overrideredirect(True)
        self.notification_window.configure(bg=TRANSPARENT)
        self.notification_window.attributes('-topmost', True)
        if os.name == 'nt':
            self.notification_window.wm_attributes('-transparentcolor', TRANSPARENT)
        self.bubble = SpeechBalloon(self.notification_window, self.scale)
        self.bubble.pack(fill='both', expand=True)
        self.bubble.canvas.bind('<ButtonPress-1>', self._drag_start)
        self.bubble.canvas.bind('<B1-Motion>', self._drag_move)
        self.bubble.canvas.bind('<ButtonRelease-1>', self._drag_release)
        workarea = monitor_workarea(0, 0, (0, 0, root.winfo_screenwidth(), root.winfo_screenheight()))
        initial_x, initial_y = initial_character_position(self._visual_bounds(), inset(workarea, int(SCREEN_MARGIN*self.scale)))
        root.geometry(f'{width}x{height}+{initial_x}+{initial_y}')
        root.bind('<Configure>', self._root_configured)
        self.tray = None
        if os.name == 'nt':
            from .desktop_tray import WindowsTray
            self.tray = WindowsTray(self.events, icon_path=ICON)
            self.tray.start()
        self.queue.submit()
        root.bind('<Map>', self._mapped)
        root.bind('<Unmap>', self._unmapped)
        root.bind('<Destroy>', self._destroy_alpha, add='+')
        self._start_animation()
        self._presence_tick()
        root.after(100, self._drain)
        root.after(3000, self._refresh)
        root.after_idle(self._initialize_alpha)

    def _initialize_alpha(self):
        if self.quitting or not self.alpha_assets:
            return
        from .desktop_alpha import create_layered_character
        self.alpha_renderer = create_layered_character(self.root, self.alpha_assets, clean_character_photo)
        self._request_alpha_frame()

    def _apply_companion_style(self, style):
        if style == self.companion_style:
            return
        images, assets, bounds = load_character_images(self.tk, style, self.scale)
        if not images:
            return
        self._close_alpha()
        self.companion_style = style
        self.images, self.alpha_assets, self.image_bounds = images, assets, bounds
        self.image = images.get(self.current_pose, images['idle'])
        self.character.itemconfigure(self.character_item, image=self.image)
        self._keep_character_visible()
        self.root.after_idle(self._initialize_alpha)

    def _request_alpha_frame(self):
        if (getattr(self, 'alpha_renderer', None) is not None and self.alpha_job is None
                and not self.hidden and not self.quitting):
            self.alpha_job = self.root.after_idle(self._render_alpha)

    def _render_alpha(self):
        self.alpha_job = None
        renderer = self.alpha_renderer
        if renderer is None or self.hidden or self.quitting:
            return
        button = self.more_button
        badge = ((button.winfo_x(), button.winfo_y(), button.winfo_width(), button.winfo_height())
                 if button.winfo_ismapped() else None)
        text = self.character.itemcget(self.busy_item, 'text')
        try:
            presented = renderer.present(self.current_pose,
                (self.root.winfo_width(), self.root.winfo_height()),
                tuple(self.character.coords(self.character_item)), badge=badge,
                busy=min(3, len(text.split())), busy_anchor=tuple(self.character.coords(self.busy_item)),
                scale=self.scale, focused=self.root.focus_get() == button)
        except (OSError, ValueError, RuntimeError):
            presented = False
        if not presented:
            self._close_alpha()
            self.root.wm_attributes('-transparentcolor', TRANSPARENT)
            self.character.itemconfigure(self.character_item, image=self.image)

    def _close_alpha(self):
        renderer = getattr(self, 'alpha_renderer', None)
        self.alpha_renderer = None
        if getattr(self, 'alpha_job', None) is not None:
            self.root.after_cancel(self.alpha_job)
            self.alpha_job = None
        if renderer is not None:
            renderer.close()

    def _destroy_alpha(self, event):
        if event.widget == self.root:
            self._close_alpha()

    def _show_menu(self, event=None):
        self.presence.activity()
        self._show_hover_badge()
        self.root.update_idletasks()
        x = self.more_button.winfo_rootx()
        y = self.more_button.winfo_rooty()+self.more_button.winfo_height()
        if event is not None and getattr(event, 'num', None) == 3:
            x, y = event.x_root, event.y_root
        self.menu_posted = True
        try:
            self.menu.tk_popup(x, y)
        finally:
            self.menu.grab_release()
        return 'break'

    def _focus_more(self, event=None):
        self._show_hover_badge()
        self.root.update_idletasks()
        self.more_button.focus_set()
        return 'break'

    def _show_hover_badge(self):
        self._cancel('hover_job')
        if not self.hidden and not self.quitting:
            self._position_badge()
            # Canvas.lift raises canvas items; use the Tk widget stacking command.
            self.more_button.tk.call('raise', self.more_button._w)

    def _position_badge(self):
        bounds = self._visual_bounds()
        root_x, root_y = self.root.winfo_x(), self.root.winfo_y()
        area = monitor_workarea(root_x+int((bounds[0]+bounds[2])/2), root_y+int((bounds[1]+bounds[3])/2),
            (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        size, gap = int(28*self.scale), int(5*self.scale)
        # The badge sits at the art's top-right shoulder, below the bubble's reserved headroom,
        # so the speech bubble can sit just above the head without covering the controls.
        x = root_x+int(bounds[2])-size-gap
        badge_area = (max(area[0], root_x), max(area[1], root_y),
                      min(area[2], root_x+self.root.winfo_width()),
                      min(area[3], root_y+self.root.winfo_height()))
        x, y = clamp_position(x, root_y+int(bounds[1]+13*self.scale), size, size, badge_area)
        self.more_button.place(x=x-root_x, y=y-root_y)
        self._request_alpha_frame()

    def _pointer_over_character(self):
        x, y = self.root.winfo_pointerxy()
        x -= self.character.winfo_rootx()
        y -= self.character.winfo_rooty()
        bounds = self.character.bbox(self.character_item)
        return bool(bounds and bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3])

    def _pointer_over_badge(self):
        if not self.more_button.winfo_ismapped():
            return False
        x, y = self.root.winfo_pointerxy()
        left, top = self.more_button.winfo_rootx(), self.more_button.winfo_rooty()
        return left <= x <= left+self.more_button.winfo_width() and top <= y <= top+self.more_button.winfo_height()

    def _hover_changed(self, event=None):
        if self._pointer_over_character() or self._pointer_over_badge():
            self._show_hover_badge()
        else:
            self._hover_leave()

    def _hover_enter(self, event=None):
        self._show_hover_badge()

    def _hover_leave(self, event=None):
        if self.hover_job is None and not self.hidden and not self.quitting:
            self.hover_job = self.root.after(150, self._hide_hover_badge)

    def _hide_hover_badge(self):
        self.hover_job = None
        if (self.menu_posted or self.root.focus_get() == self.more_button
                or self._pointer_over_character() or self._pointer_over_badge()):
            return
        self.more_button.place_forget()
        self._request_alpha_frame()

    def _badge_focus_in(self, event=None):
        self.more_button.itemconfigure(self.badge_outline, outline='#d4c2ff', width=2)
        self._show_hover_badge()

    def _badge_focus_out(self, event=None):
        self.more_button.itemconfigure(self.badge_outline, outline='#8b7cae', width=1)
        self._hover_leave()
        self._request_alpha_frame()

    def _menu_closed(self, event=None):
        self.menu_posted = False
        self._hover_leave()

    def _root_configured(self, event):
        if event.widget == self.root:
            if self.more_button.winfo_ismapped():
                self._position_badge()
            self._anchor_notification()
            self._request_alpha_frame()

    def _visual_bounds(self):
        image=getattr(self,'image',None)
        if image is not None:
            # Canvas bbox rounds the animated image position to integer pixels.
            # Measure its resting size directly so panels do not follow that rounding jitter.
            left=self.character_anchor[0]-image.width()/2
            top=self.character_anchor[1]-image.height()/2
            bounds=(left,top,left+image.width(),top+image.height())
        else:
            bounds = self.character.bbox(self.character_item)
            if not bounds:
                return (0, 0, self.root.winfo_width(), self.root.winfo_height())
            x, y = self.character.coords(self.character_item)
            left = bounds[0]-x+self.character_anchor[0]
            top = bounds[1]-y+self.character_anchor[1]
        ink = self.image_bounds.get(self.current_pose, self.image_bounds.get('idle'))
        if ink:
            bounds = (left+ink[0], top+ink[1], left+ink[2], top+ink[3])
        else:
            bounds = (left, top, left+bounds[2]-bounds[0], top+bounds[3]-bounds[1])
        horizontal = math.ceil(1.5*self.scale)
        vertical = math.ceil(13*self.scale)
        return bounds[0]-horizontal, bounds[1]-vertical, bounds[2]+horizontal, bounds[3]+vertical

    def _keep_character_visible(self):
        bounds = self._visual_bounds()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        area = monitor_workarea(x+int((bounds[0]+bounds[2])/2), y+int((bounds[1]+bounds[3])/2),
            (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        target = clamp_visual_position(x, y, bounds, inset(area, int(SCREEN_MARGIN*self.scale)))
        if target != (x, y):
            self.root.geometry(f'+{target[0]}+{target[1]}')

    def _scene_bounds(self):
        """The companion's resting visible bounds and the work area of its monitor."""
        bounds=self._visual_bounds()
        x,y=self.root.winfo_x(),self.root.winfo_y()
        visible=(x+bounds[0],y+bounds[1],x+bounds[2],y+bounds[3])
        area=monitor_workarea((visible[0]+visible[2])/2,(visible[1]+visible[3])/2,
            (0,0,self.root.winfo_screenwidth(),self.root.winfo_screenheight()))
        return visible,area

    def _anchor_notification(self):
        """Lay out the character, its speech bubble and an open connection panel; True when the bubble shows.

        Owner rule (UI overlap audit gate): the three never overlap and all stay inside the work area.
        Re-run on character moves, panel resizes, monitor/work-area changes (presence ticks) and text changes.
        """
        if self.hidden or self.quitting:
            return False
        visible,area=self._scene_bounds()
        gap, margin = int(BUBBLE_GAP*self.scale), int(SCREEN_MARGIN*self.scale)
        width = int(min(BUBBLE_MAX_WIDTH*self.scale, area[2]-area[0]-2*margin))
        self.bubble.configure(width=width, max_height=None)
        natural = self.bubble.required_height()
        panel = self.activation_window
        frame = self._panel_frame() if panel is not None else None
        if frame is not None:
            # Desired client size: the default, or what the user resized it to (a size we did not set).
            current = (panel.winfo_width(), panel.winfo_height()) if panel.winfo_ismapped() else None
            applied=getattr(self,'activation_applied',None)
            if current and applied is not None and min(current) >= 50 and current != applied:
                self.activation_desired = current
            client = getattr(self, 'activation_desired', None) or (int(460*self.scale), int(300*self.scale))
        panel_size = None if frame is None else (client[0]+frame[0]+frame[2], client[1]+frame[1]+frame[3])
        layout = lambda height: layout_scene(visible, (width, height), panel_size, area, gap=gap, margin=margin,
                                             panel_minimum=(int(PANEL_MIN_SIZE[0]*self.scale), int(PANEL_MIN_SIZE[1]*self.scale)))
        presence=getattr(self,'presence',None)
        show_bubble=presence.state()['bubble_visible'] if presence is not None else self.notification_window.winfo_ismapped()
        # A hidden notification must not reserve a phantom gap beside the character.
        scene = layout(natural) if show_bubble else {
            'bubble':None,'bubble_in_panel':False,
            'panel':panel_layout(visible,panel_size,area,gap=gap,margin=margin,
                minimum=(int(PANEL_MIN_SIZE[0]*self.scale),int(PANEL_MIN_SIZE[1]*self.scale))) if panel_size else None}
        if scene['bubble'] is not None and scene['bubble'][3] < natural:
            # A height cap shortens the text; lay out once more at the drawn height.
            self.bubble.configure(width=scene['bubble'][2], max_height=scene['bubble'][3])
            scene = layout(self.bubble.required_height())
        if scene['panel'] is not None:
            x, y, w, h = scene['panel']
            applied = (max(1, w-frame[0]-frame[2]), max(1, h-frame[1]-frame[3]))
            geometry = f'{applied[0]}x{applied[1]}+{x}+{y}'
            if geometry != getattr(self, 'activation_geometry', None):
                self.activation_geometry, self.activation_applied = geometry, applied
                panel.geometry(geometry)
            # A suppressed bubble's words go to the panel's status line instead.
            self.activation_note.configure(text=self.bubble.text if scene['bubble_in_panel'] else '')
        if scene['bubble'] is None:
            self.notification_window.withdraw()
            return False
        x, y, width, height = scene['bubble']
        self.bubble.configure(width=width, tail_side=scene['bubble_side'], tail_x=scene['tail_x'])
        self.notification_window.geometry(f'{width}x{height}+{x}+{y}')
        return True

    def _panel_frame(self, panel=None):
        """(left, top, right, bottom) window decoration around the panel's client area, in pixels."""
        panel = self.activation_window if panel is None else panel
        try:
            left, top = panel.winfo_rootx()-panel.winfo_x(), panel.winfo_rooty()-panel.winfo_y()
        except self.tk.TclError:
            left, top = 0, 0
        if not (0 < left < 40 and 0 < top < 80):
            left, top = int(8*self.scale), int(31*self.scale)      # not mapped yet: Windows frame estimate
        return left, top, left, left

    def _position_history_panel(self):
        """Open beside the companion; retain a user's placement while it remains on this monitor."""
        panel=self.panel
        visible,area=self._scene_bounds()
        margin,gap=int(SCREEN_MARGIN*self.scale),int(BUBBLE_GAP*self.scale)
        frame=self._panel_frame(panel)
        positioned=getattr(self,'history_workarea',None) is not None
        current=(panel.winfo_width(),panel.winfo_height())
        x,y=panel.winfo_x(),panel.winfo_y()
        user_placed=(x,y,*current)!=getattr(self,'history_applied',None)
        if (positioned and self.history_workarea==area and x>=area[0]+margin and y>=area[1]+margin
                and x+current[0]+frame[0]+frame[2]<=area[2]-margin
                and y+current[1]+frame[1]+frame[3]<=area[3]-margin
                and (user_placed or getattr(self,'history_character',None)==visible)):
            return
        client=current if positioned and min(current)>=50 else (int(620*self.scale),int(650*self.scale))
        bubble=None
        if self.notification_window.winfo_ismapped():
            window=self.notification_window
            bx,by=window.winfo_x(),window.winfo_y()
            bubble=(bx,by,bx+window.winfo_width(),by+window.winfo_height())
        outer=(client[0]+frame[0]+frame[2],client[1]+frame[1]+frame[3])
        rect=panel_layout(visible,outer,area,bubble_rect=bubble,gap=gap,margin=margin,
                          minimum=(int(PANEL_MIN_SIZE[0]*self.scale),int(PANEL_MIN_SIZE[1]*self.scale)))
        if rect is None:
            # If the character fills a very small display, keep the controls reachable.
            rect=(area[0]+margin,area[1]+margin,max(1,area[2]-area[0]-2*margin),
                  max(1,area[3]-area[1]-2*margin))
        x,y,width,height=rect
        width=max(1,width-frame[0]-frame[2])
        height=max(1,height-frame[1]-frame[3])
        panel.minsize(min(int(480*self.scale),width),min(int(480*self.scale),height))
        panel.geometry(f'{width}x{height}+{x}+{y}')
        self.history_workarea=area
        self.history_applied=(x,y,width,height)
        self.history_character=visible

    def _position_character(self, offset=(0, 0)):
        x, y = self.character_anchor
        self.character.coords(self.character_item, x+offset[0]*self.scale, y+offset[1]*self.scale)
        self.character.coords(self.busy_item, x, y+111*self.scale)
        self._request_alpha_frame()

    def _mapped(self, event):
        if event.widget == self.root:
            self.hidden = False
            self._start_animation()
            self._presence_tick()

    def _unmapped(self, event):
        if event.widget == self.root:
            self.hidden = True
            self._stop_visuals()

    def _pending_work(self):
        if not (self.view and self.view['active'] and self.view['history']):
            return False
        return active_history_row(self.view['history']) is not None

    def _busy(self):
        return self._pending_work() or bool(self.view and self.view['active'] and (
            self.view.get('label') in ('Starting', 'Working') or self.view.get('connection_busy')))

    def _animate(self):
        self.animation_job = None
        if self.hidden or self.quitting or self.root.state() != 'normal':
            return
        now = self.clock()
        busy = self._busy()
        age = now-self.notice_started if self.notice_started is not None else None
        x, y, dots = motion_frame(now-self.animation_started, busy, age, self.reduced_motion)
        if self.current_pose == 'relax':
            x, y = 0, 0
        self._position_character((x, y))
        self.character.itemconfigure(self.busy_item,
            text=('• • •' if self.reduced_motion else '• '*dots) if busy else '')
        if not self.reduced_motion:
            self.animation_job = self.root.after(50, self._animate)

    def _start_animation(self):
        if self.animation_job is None and not self.hidden and not self.quitting:
            self._animate()

    def _cancel(self, name):
        value = getattr(self, name)
        if value is not None:
            self.root.after_cancel(value)
            setattr(self, name, None)

    def _stop_animation(self):
        self._cancel('animation_job')

    def _stop_visuals(self):
        for name in ('animation_job', 'presence_job', 'fade_job', 'poke_job', 'hover_job'):
            self._cancel(name)
        self.menu_posted = False
        self.menu.unpost()
        self.more_button.place_forget()
        self.notification_window.withdraw()
        self._dismiss_activation()
        if getattr(self, 'alpha_job', None) is not None:
            self.root.after_cancel(self.alpha_job)
            self.alpha_job = None

    def _set_motion(self, reduced):
        self.reduced_motion = bool(reduced)
        self._stop_animation()
        self._cancel('fade_job')
        self._position_character()
        self._start_animation()
        self._sync_presence()

    def _presence_tick(self):
        if self.presence_job is not None or self.hidden or self.quitting:
            return
        self._sync_presence()
        self.presence_job = self.root.after(250, self._presence_next)

    def _presence_next(self):
        self.presence_job = None
        self._presence_tick()

    def _sync_presence(self):
        if self.hidden or self.quitting:
            return
        state = self.presence.state()
        pose = state['pose']
        # Accept both descriptive and asset pose names from the pure controller.
        pose = {'relaxed': 'relax', 'surprised': 'poke'}.get(pose, pose)
        if pose != self.current_pose:
            self.current_pose = pose
            image = self.images.get(pose, self.images.get('idle'))
            if image:
                self.image = image
                self.character.itemconfigure(self.character_item, image=image)
                self._keep_character_visible()
        if state['bubble_visible']:
            self._cancel('fade_job')
            self.notification_window.attributes('-alpha', 1.0)
            self.bubble.configure(text=state['bubble_text'])
            if self._anchor_notification():
                self.notification_window.deiconify()
        elif self.notification_window.state() != 'withdrawn' and self.fade_job is None:
            if self.reduced_motion:
                self.notification_window.withdraw()
            else:
                self._fade_notification(1.0)
        self._request_alpha_frame()

    def _fade_notification(self, alpha):
        self.fade_job = None
        if self.hidden or self.quitting:
            self.notification_window.withdraw()
            return
        if self.presence.state()['bubble_visible']:
            self._sync_presence()
            return
        alpha -= .15
        if alpha <= 0:
            self.notification_window.withdraw()
            self.notification_window.attributes('-alpha', 1.0)
        else:
            self.notification_window.attributes('-alpha', alpha)
            self.fade_job = self.root.after(45, lambda: self._fade_notification(alpha))

    def _drag_start(self, event):
        self.presence.activity()
        self.gesture.begin(event.x_root, event.y_root)
        self.drag = (event.x_root-self.root.winfo_x(), event.y_root-self.root.winfo_y(),
                     event.x_root, event.y_root)

    def _drag_move(self, event):
        if not self.drag:
            return
        self.gesture.move(event.x_root, event.y_root)
        if max(abs(event.x_root-self.drag[2]), abs(event.y_root-self.drag[3])) < 6*self.scale:
            return
        self._cancel('poke_job')
        workarea = monitor_workarea(event.x_root, event.y_root,
            (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        x, y = clamp_visual_position(event.x_root-self.drag[0], event.y_root-self.drag[1],
                                     self._visual_bounds(), inset(workarea, int(SCREEN_MARGIN*self.scale)))
        self.root.geometry(f'+{x}+{y}')
        self._anchor_notification()

    def _drag_release(self, event):
        click = self.gesture.release(event.x_root, event.y_root)
        self.drag = None
        if click and event.widget == self.character and self.clock() >= self.suppress_poke_until:
            self._cancel('poke_job')
            self.poke_job = self.root.after(self.poke_delay, self._poke)

    def _poke(self):
        self.poke_job = None
        if not self.hidden and not self.quitting:
            self.presence.poke()
            self.notice_started = self.clock()
            self._sync_presence()

    def _double_click(self, event):
        self._cancel('poke_job')
        self.suppress_poke_until = self.clock()+self.poke_delay/1000
        self.show_panel('History')
        return 'break'

    def hide(self):
        self.hidden = True
        self._stop_visuals()
        if self.panel:
            self.panel.withdraw()
        if self.tray and self.tray.available:
            self.root.withdraw()
        else:
            self.root.overrideredirect(False)
            self.root.iconify()

    def show(self):
        self.hidden = False
        self.presence.activity()
        self.root.deiconify()
        self.root.overrideredirect(True)
        self.root.lift()
        self.root.focus_force()
        self._start_animation()
        self._presence_tick()

    def _notify(self, text, key):
        self.presence.notify(text, key)
        self._sync_presence()

    def _command(self, command, payload=None):
        self.presence.activity()
        if self.queue.submit(command, payload):
            self.pending = True
            self.status.configure(text='Working…')
            if command == 'start':
                self._show_activation()
            return True
        message = ('This window is closing. The action was not started.' if self.queue.closed else
                   'Another app action is pending. This action was not started; try again when it finishes.')
        self.status.configure(text='Action not queued')
        if hasattr(self, 'settings_message'):
            self.settings_message.configure(text=message)
        if hasattr(self, 'behavior_message'):
            self.behavior_message.configure(text=message)
        self._notify(message, ('command-not-queued', command))
        return False

    def _refresh(self):
        if not self.pending and not self.quitting:
            self.pending = self.queue.submit()
        if not self.quitting:
            self.root.after(3000, self._refresh)

    def _drain(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event == 'show':
                    self.show()
                elif event == 'hide':
                    self.hide()
                elif event == 'quit':
                    self.quit()
                elif event == 'tray_error':
                    self.show()
                    self._notify('The tray icon is unavailable. Hide will minimize to your taskbar.', 'tray-error')
        except queue.Empty:
            pass
        try:
            while True:
                kind, value = self.queue.results.get_nowait()
                self.pending = False
                if kind == 'quit':
                    self.queue.closed = True
                    if self.tray:
                        self.tray.stop()
                    self._close_alpha()
                    self.root.destroy()
                    return
                if kind == 'behavior_saved':
                    self.behavior_draft.saved(value['signature'], value['revision'], value['registration'])
                    if self.view:
                        self.view = {**self.view, 'behavior_revision': value['revision'],
                            'behavior_registration': value['registration'],
                            'settings': {**self.view['settings'], 'reply_behavior': value['preferences']}}
                    self._render_behavior_state()
                elif kind == 'learning_review':
                    self._show_learning_review(value)
                elif kind == 'behavior_error':
                    self.behavior_draft.failed(value)
                    self._render_behavior_state()
                elif kind in ('error', 'settings_error'):
                    if kind == 'settings_error':
                        self.behavior_draft.failed(value)
                        self._render_behavior_state()
                    self.quitting = False
                    self.status.configure(text='Needs attention')
                    self._activation_error(value)
                    self._notify(value, ('error', value))
                    self._start_animation()
                    self._presence_tick()
                    if self.panel:
                        self.settings_message.configure(text=value)
                else:
                    self._render(value)
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def _render(self, view):
        self.view = view
        if hasattr(self, 'companion_style'):
            self._apply_companion_style(view['settings'].get('companion_style', self.companion_style))
        if getattr(self,'settings_loaded',False) and 'companion_style' in self.settings:
            self.settings['companion_style'].set(view['settings']['companion_style'])
        self._update_activation(view)
        if self.reduced_motion != view['settings'].get('reduced_motion', False):
            self._set_motion(view['settings'].get('reduced_motion', False))
        self.status.configure(text=view['label'])
        bubble = view['error'] or view['bubble']
        history = view['history']
        working_row = active_history_row(history) if view['active'] else None
        row = working_row or next((item for item in history if item['raw_state'] != 'ignored'), None)
        event = (row['key'], row['raw_state'], row.get('progress_state')) if row else None
        fresh_event = self.history_seen and event != self.last_history_event
        if fresh_event and row:
            self.notice_started = self.clock()
            if row['raw_state'] in ('sent', 'rejected'):
                bubble = message_notification(row)
                if self.hidden and self.tray:
                    self.tray.notify(bubble)
        self.last_history_event = event
        self.history_seen = True
        busy = self._busy()
        self.presence.set_busy(busy)
        if working_row:
            bubble = message_notification(working_row, view['settings'].get('send_mode', 'auto')) or bubble
        elif row and row['raw_state'] in ('uncertain', 'prepared'):
            bubble = message_notification(row) or bubble
        alarm = view.get('native_alarm')
        if alarm and alarm['id'] != getattr(self, 'native_alarm_seen', None):
            self.native_alarm_seen = alarm['id']
            if isinstance(alarm.get('at'), (int, float)) and self.clock() - alarm['at'] < 86400:
                bubble = native_alarm_notification(alarm)
                if self.hidden and self.tray:
                    self.tray.notify(bubble)
        if self.asset_missing:
            bubble += '\nCharacter image unavailable.'
        self._notify(bubble, (view['label'], view['error'], event, busy))
        if self.reduced_motion:
            self.character.itemconfigure(self.busy_item, text='• • •' if busy else '')
            self._request_alpha_frame()
        if self.panel:
            self.start_button.configure(state='normal' if view['can_start'] else 'disabled')
            self.pause_button.configure(state='normal' if view['owned'] else 'disabled')
            locked = view['active'] or view['login_active']
            signed_in = view.get('signed_in', False) and not view.get('interactive_login_required', True)
            self.signin_button.configure(text='Signing in…' if view['login_active'] and not view.get('channel_login_active') else 'Signed in' if signed_in else 'Sign in to Microsoft',
                                         state='disabled' if locked or signed_in else 'normal')
            self.reconnect_button.configure(state='disabled' if locked else 'normal')
            self.auth_note.configure(text='Microsoft sign-in is saved on this PC. Reconnect if permission was revoked.' if signed_in else
                                     'Sign in to Microsoft to connect this registration.')
            if hasattr(self,'channel_signin_button'):
                channel_access=view.get('channel_access',{})
                channel_ready=channel_access.get('state')=='ready'
                self.channel_signin_button.configure(
                    text='Waiting for channel sign-in…' if view.get('channel_login_active') else
                         'Channel access saved' if channel_ready else 'Enable channel access',
                    state='disabled' if view['login_active'] or not signed_in or channel_ready else 'normal')
                self.channel_auth_note.configure(text=channel_access_message(channel_access,view.get('channel_discovery')))
                if hasattr(self,'connection_channel_button'):
                    self.connection_channel_button.configure(
                        text=self.channel_signin_button['text'],state=self.channel_signin_button['state'])
                    self.connection_channel_note.configure(text=channel_access_message(channel_access,view.get('channel_discovery')))
            self.save_button.configure(state='disabled' if locked or self.behavior_draft.saving else 'normal')
            if hasattr(self, 'setup_button'):
                self.setup_button.configure(state='disabled' if locked else 'normal')
            self.connection_note.configure(text=('Pause replies before changing the app IDs or relay settings. Optional channel access can be enabled while chats keep running.' if view['active'] else
                'Choose automatic relay, or enter a public HTTPS URL.' if not view['ready'] else
                'Start creates a temporary secure relay in automatic mode. Its address changes on restart; it has no uptime guarantee.'
                if view['settings']['mode'] == 'automatic' else 'Your own relay is configured. Start checks sign-in and connects Teams.'))
            self.provider_note.configure(text=view['provider_note'])
            if not self.settings_loaded:
                for key, variable in self.settings.items():
                    value = view['settings'][key]
                    variable.set(value)
                self._load_behavior(view['settings']['reply_behavior'], view.get('work_folders_fallback', []))
                self.settings_loaded = True
            elif (not self.behavior_draft.saving and not self.behavior_draft.dirty(self._behavior_signature())
                    and (self.behavior_draft.revision != view.get('behavior_revision')
                         or self.behavior_draft.registration != view.get('behavior_registration'))):
                self._load_behavior(view['settings']['reply_behavior'], view.get('work_folders_fallback', []))
            self._render_behavior_state()
            diagnostics = view.get('diagnostics', 'Connection details are not available yet.')
            if diagnostics != self.diagnostics_signature:
                self.diagnostics_signature = diagnostics
                scroll = self.connection_text.yview()
                self.connection_text.configure(state='normal')
                self.connection_text.delete('1.0', 'end')
                self.connection_text.insert('end', diagnostics)
                self.connection_text.configure(state='disabled')
                self.connection_text.yview_moveto(scroll[0])
            signature = tuple((r['key'], r['state'], r['question'], r['reply']) for r in history)
            if signature != self.history_signature:
                self.history_signature = signature
                position = history_position(self.history, getattr(self, 'history_marks', {}))
                self.history.configure(state='normal')
                self.history.delete('1.0', 'end')
                for mark in getattr(self, 'history_marks', {}).values():
                    self.history.mark_unset(mark)
                self.history_marks = {}
                if not history:
                    self.history.insert('end', 'No conversations yet.\n\nOnce connected, new eligible Teams messages and replies appear here. Previous Teams messages are not imported.\n')
                for row in history:
                    mark = 'history-row-' + str(len(self.history_marks))
                    self.history.mark_set(mark, 'end-1c')
                    self.history.mark_gravity(mark, 'left')
                    self.history_marks[row['key']] = mark
                    self.history.insert('end', f"{row['created']}  ·  {row['state']}  ·  {row['provider'] or 'Provider pending'}\n", 'meta')
                    self.history.insert('end', 'Message\n', 'label')
                    self.history.insert('end', (row['question'] or 'Message content expired.') + '\n\n')
                    self.history.insert('end', 'Reaction\n' if row.get('action') == 'react' else 'Reply\n', 'label')
                    self.history.insert('end', (row['reply'] or 'No final reply yet.') + '\n\n' + '─'*35 + '\n\n')
                self.history.configure(state='disabled')
                restore_history_position(self.history, position, self.history_marks)
        self._resume_if_requested(view)

    def _resume_if_requested(self, view):
        if not self.resume_requested:
            return
        self.resume_requested = False
        if view['can_start'] and not view['active'] and not chat_login_active(view):
            self._command('start')

    def show_panel(self, tab):
        self.presence.activity()
        self.menu.unpost()
        if not self.panel:
            self._make_panel()
        self._position_history_panel()
        self.panel.deiconify()
        self.tabs.select({'History': self.history_tab, 'Connection': self.connection_tab,
                          'Reply behavior': self.behavior_tab}.get(tab, self.settings_tab))
        self.panel.lift()
        self.tabs.focus_set()
        if self.view:
            self._render(self.view)

    def _fit_companion(self):
        # The mascot footprint is fixed; only the independent notification resizes.
        self._anchor_notification()

    def _make_panel(self):
        from tkinter.scrolledtext import ScrolledText
        tk, ttk = self.tk, self.ttk
        self.panel = tk.Toplevel(self.root)
        self.panel.withdraw()
        self.panel.title('Teams companion · History and settings')
        if os.name == 'nt':
            try:
                self.panel.iconbitmap(str(ICON))
            except tk.TclError:
                pass
        self.panel.protocol('WM_DELETE_WINDOW', self.panel.withdraw)
        self.panel.bind('<Escape>', lambda event: self.panel.withdraw())
        self.tabs = ttk.Notebook(self.panel)
        self.tabs.pack(fill='both', expand=True, padx=12, pady=12)
        self.history_tab, self.settings_tab = ttk.Frame(self.tabs), ttk.Frame(self.tabs, padding=16)
        self.tabs.add(self.history_tab, text='History')
        self.tabs.add(self.settings_tab, text='Settings')
        self.connection_tab = ttk.Frame(self.tabs)
        self.tabs.add(self.connection_tab, text='Connection')
        connection_actions = ttk.Frame(self.connection_tab)
        connection_actions.pack(fill='x', padx=8, pady=8)
        ttk.Label(connection_actions, text='Connection progress and recent events', font=('Segoe UI', 10, 'bold')).pack(side='left')
        self.copy_diagnostics_button = ttk.Button(connection_actions, text='Copy diagnostics', command=self.copy_diagnostics)
        self.copy_diagnostics_button.pack(side='right')
        channel_connection=ttk.Frame(self.connection_tab,padding=(8,4))
        channel_connection.pack(fill='x')
        self.connection_channel_note=ttk.Label(channel_connection,text='Checking optional channel access…',wraplength=500)
        self.connection_channel_note.pack(fill='x',pady=(0,4))
        self.connection_channel_button=ttk.Button(channel_connection,text='Enable channel access',
            command=lambda:self._command('channel_sign_in'))
        self.connection_channel_button.pack(anchor='w')
        self.connection_text = ScrolledText(self.connection_tab, wrap='word', font=('Segoe UI', 10),
            padx=12, pady=12, bg='#ffffff', fg='#202339', takefocus=True)
        self.connection_text.pack(fill='both', expand=True)
        self.connection_text.configure(state='disabled')
        self._make_behavior_tab()
        ttk.Label(self.history_tab, text='Recent local conversations · Read only · Select text to copy', wraplength=530).pack(anchor='w', padx=8, pady=8)
        self.history = ScrolledText(self.history_tab, wrap='word', font=('Segoe UI', 10), padx=12, pady=12,
                                    bg='#ffffff', fg='#202339', insertbackground='#202339', takefocus=True)
        self.history.pack(fill='both', expand=True)
        self.history.tag_configure('meta', foreground='#415378', spacing1=6)
        self.history.tag_configure('label', font=('Segoe UI', 10, 'bold'))
        self.history.configure(state='disabled')
        settings_canvas = self.settings_canvas = tk.Canvas(self.settings_tab, highlightthickness=0)
        settings_scroll = ttk.Scrollbar(self.settings_tab, orient='vertical', command=settings_canvas.yview)
        settings_canvas.configure(yscrollcommand=settings_scroll.set)
        settings_scroll.pack(side='right', fill='y')
        settings_canvas.pack(side='left', fill='both', expand=True)
        frame = ttk.Frame(settings_canvas, padding=(0, 0, 8, 12))
        settings_window = settings_canvas.create_window((0, 0), window=frame, anchor='nw')
        frame.bind('<Configure>', lambda event: settings_canvas.configure(scrollregion=settings_canvas.bbox('all')))
        def settings_size(event):
            settings_canvas.itemconfigure(settings_window, width=event.width)
            def fit_labels(parent):
                for child in parent.winfo_children():
                    if child.winfo_class() == 'TLabel':
                        child.configure(wraplength=max(180, event.width-24))
                    fit_labels(child)
            fit_labels(frame)
        settings_canvas.bind('<Configure>', settings_size)
        ttk.Label(frame, text='Microsoft account setup', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
        self.settings = {key: tk.StringVar() for key in ('provider', 'send_mode', 'public_url', 'port', 'client_id', 'tenant_id', 'mode', 'companion_style')}
        self.settings['reduced_motion'] = tk.BooleanVar(value=False)
        self.setup_button = ttk.Button(frame, text='Open setup wizard', command=self._open_setup)
        self.setup_button.pack(anchor='w', pady=(4, 8))
        ttk.Label(frame, text='Chibi appearance').pack(anchor='w', pady=(8, 4))
        ttk.Label(frame, text='Choose a companion. Your choice saves immediately and keeps replies connected.').pack(anchor='w')
        characters = ttk.Frame(frame)
        characters.pack(fill='x', pady=(6, 10))
        self.character_previews = character_picker(characters, tk, ttk, self.settings['companion_style'],
                                                   on_select=self._choose_character)
        for key, label in (('client_id', 'Application (client) ID'), ('tenant_id', 'Directory (tenant) ID')):
            ttk.Label(frame, text=label).pack(anchor='w', pady=(12,4))
            ttk.Entry(frame, textvariable=self.settings[key]).pack(fill='x')
        ttk.Label(frame, text='Copy these IDs from Microsoft Entra → App registrations → Overview. Changing them requires sign-in again and keeps each registration’s history separate.', wraplength=520).pack(fill='x', pady=(6,16))
        ttk.Label(frame, text='Teams connection', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
        self.connection_note = ttk.Label(frame, text='Loading…', wraplength=520, justify='left')
        self.connection_note.pack(fill='x', pady=(4, 12))
        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='Start replies', command=lambda: self._command('start'), state='disabled')
        self.start_button.pack(side='left', padx=(0, 6))
        self.pause_button = ttk.Button(actions, text='Pause replies', command=lambda: self._command('stop'), state='disabled')
        self.pause_button.pack(side='left', padx=(0, 6))
        self.signin_button = ttk.Button(actions, text='Sign in to Microsoft', command=lambda: self._command('sign_in'))
        self.signin_button.pack(side='left')
        self.auth_note = ttk.Label(frame, text='Checking saved Microsoft sign-in…', wraplength=520)
        self.auth_note.pack(fill='x', pady=(8, 4))
        self.reconnect_button = ttk.Button(frame, text='Reconnect Microsoft', command=lambda: self._command('reconnect'))
        self.reconnect_button.pack(anchor='w')
        ttk.Label(frame, text='Saved sign-in is checked locally. Start replies checks Microsoft access; reconnect if your access or consent changed.', wraplength=520).pack(fill='x', pady=(4, 0))
        self.channel_signin_button=ttk.Button(frame,text='Enable channel access',
            command=lambda:self._command('channel_sign_in'))
        self.channel_signin_button.pack(anchor='w',pady=(12,4))
        self.channel_auth_note=ttk.Label(frame,text='Checking optional channel access…',wraplength=520,justify='left')
        self.channel_auth_note.pack(fill='x',pady=(0,8))
        ttk.Label(frame, text='Relay setup').pack(anchor='w', pady=(15,4))
        mode = ttk.Combobox(frame, textvariable=self.settings['mode'], values=('automatic','manual'), state='readonly', width=24)
        mode.pack(anchor='w')
        self.relay_options = ttk.Frame(frame)
        self.relay_options.pack(fill='x', pady=(6, 0))
        self.automatic_relay_note = ttk.Label(self.relay_options,
            text='Automatic sets up the secure connection when you Start replies. No Azure subscription or Cloudflare account is needed.', wraplength=520)
        self.manual_relay_frame = ttk.Frame(self.relay_options)
        ttk.Label(self.manual_relay_frame, text='Public HTTPS notification URL').pack(anchor='w', pady=(4, 4))
        self.manual_url_entry = ttk.Entry(self.manual_relay_frame, textvariable=self.settings['public_url'])
        self.manual_url_entry.pack(fill='x')
        ttk.Label(self.manual_relay_frame, text='Use the notification address from a stable relay you already manage.', wraplength=520).pack(fill='x', pady=(6, 0))
        self.settings['mode'].trace_add('write', self._update_relay_fields)
        self._update_relay_fields()
        for key, label, choices in (('provider', 'Local AI provider', ('auto', 'codex', 'claude')),
                                     ('send_mode', 'Reply mode (draft saves without sending)', ('auto', 'draft'))):
            ttk.Label(frame, text=label).pack(anchor='w', pady=(15, 4))
            ttk.Combobox(frame, textvariable=self.settings[key], values=choices, state='readonly', width=24).pack(anchor='w')
        self.provider_note = ttk.Label(frame, text='', wraplength=520)
        self.provider_note.pack(fill='x', pady=(6, 0))
        advanced_section = ttk.Frame(frame)
        advanced_section.pack(fill='x', pady=(15, 0))
        self.advanced_open = tk.BooleanVar(value=False)
        ttk.Checkbutton(advanced_section, text='Advanced connection settings', variable=self.advanced_open,
                        command=self._update_advanced_fields).pack(anchor='w')
        self.advanced_frame = ttk.Frame(advanced_section)
        ttk.Label(self.advanced_frame, text='Local receiver port').pack(anchor='w', pady=(8, 4))
        self.receiver_port_entry = ttk.Entry(self.advanced_frame, textvariable=self.settings['port'])
        self.receiver_port_entry.pack(fill='x')
        self.save_button = ttk.Button(frame, text='Save settings', command=self._save_settings)
        self.save_button.pack(anchor='w', pady=(16, 4))
        self.settings_message = ttk.Label(frame, text='Changes stay on this PC. Personal files and credentials are protected.', wraplength=520)
        self.settings_message.pack(fill='x', pady=4)
        top = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text='Keep companion above other windows', variable=top,
                        command=lambda: self._set_topmost(bool(top.get()))).pack(anchor='w', pady=8)
        ttk.Label(frame, text='Hide keeps the tray icon available. Quit stops only a worker started by this desktop app.', wraplength=520).pack(fill='x', pady=(8, 0))
        ttk.Checkbutton(frame, text='Reduce animation (applies after Save settings)', variable=self.settings['reduced_motion']).pack(anchor='w',pady=8)
        self.panel_wheel = PanelWheelRouter(self.panel, self._panel_scroll_target)

    def _panel_scroll_target(self):
        selected = self.tabs.select()
        return {str(self.settings_tab): self.settings_canvas,
                str(self.behavior_tab): self.behavior_canvas,
                str(self.history_tab): self.history}.get(selected)

    def _make_behavior_tab(self):
        from tkinter.scrolledtext import ScrolledText
        tk, ttk = self.tk, self.ttk
        self.behavior_tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(self.behavior_tab, text='Reply behavior')
        header = ttk.Frame(self.behavior_tab)
        header.pack(fill='x', pady=(0, 6))
        ttk.Label(header, text='How replies should sound', font=('Segoe UI', 12, 'bold')).pack(side='left')
        self.behavior_save_button = ttk.Button(header, text='Save changes', command=self._save_behavior)
        self.behavior_save_button.pack(side='right')
        self.behavior_discard_button = ttk.Button(header, text='Discard edits', command=self._discard_behavior)
        self.behavior_discard_button.pack(side='right', padx=(6, 6))
        self.behavior_message = ttk.Label(self.behavior_tab,
            text='Changes apply before the next reply, without reconnecting Teams.', wraplength=530)
        self.behavior_message.pack(fill='x', pady=(0, 10))
        canvas = self.behavior_canvas = tk.Canvas(self.behavior_tab, highlightthickness=0)
        scrollbar = ttk.Scrollbar(self.behavior_tab, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        form = ttk.Frame(canvas, padding=(0, 0, 10, 16))
        slot = canvas.create_window((0, 0), window=form, anchor='nw')
        form.bind('<Configure>', lambda event: canvas.configure(scrollregion=canvas.bbox('all')))
        def resize(event):
            canvas.itemconfigure(slot, width=event.width)
            def fit(parent):
                for child in parent.winfo_children():
                    if child.winfo_class() == 'TLabel':
                        child.configure(wraplength=max(180, event.width-36))
                    fit(child)
            fit(form)
            self.behavior_message.configure(wraplength=max(180, event.width-16))
        canvas.bind('<Configure>', resize)
        self.behavior_choices = {
            'tone': {'Natural': 'natural', 'Professional': 'professional', 'Direct': 'direct'},
            'length': {'Short': 'short', 'Balanced': 'balanced', 'Detailed': 'detailed'},
            'clarification': {'Answer the supported part first': 'answer_first', 'Ask when more information is needed': 'ask_when_needed'},
            'acknowledgement_mode': {'Natural': 'natural', 'Exact text': 'fixed'},
        }
        string_keys = ('display_name', 'role', 'tone', 'length', 'clarification',
                       'acknowledgement_mode', 'acknowledgement_text', 'acknowledgement_delay', 'memory_turns',
                       'native_timeout_seconds', 'native_workspace')
        self.behavior_vars = {key: tk.StringVar() for key in string_keys}
        for key in ('direct_messages', 'group_mentions', 'channel_mentions', 'general_chat', 'acknowledgement', 'daily_activity',
                    'image_analysis', 'reactions', 'selective_replies', 'conversation_learning','discover_channels',
                    'web_research', 'jira_comments', 'code_edits', 'project_checks',
                    'confluence_edits', 'jira_comment_writes', 'jira_issue_writes', 'pr_reviews'):
            self.behavior_vars[key] = tk.BooleanVar()
        voice = ttk.LabelFrame(form, text='Identity and voice', padding=12)
        voice.pack(fill='x', pady=(0, 12))
        for key, label in (('display_name', 'Your name (optional)'), ('role', 'Your role')):
            ttk.Label(voice, text=label).pack(anchor='w', pady=(6, 4))
            ttk.Entry(voice, textvariable=self.behavior_vars[key]).pack(fill='x')
        ttk.Label(voice, text='Leave your name blank to use your signed-in Microsoft display name. Set your role and tone here, then describe your personality in the reply-style instructions below. Replies stay truthful about automation when asked.', wraplength=500).pack(fill='x', pady=(6, 8))
        for key, label in (('tone', 'Tone'), ('length', 'Answer length'), ('clarification', 'When information is missing')):
            ttk.Label(voice, text=label).pack(anchor='w', pady=(8, 4))
            ttk.Combobox(voice, textvariable=self.behavior_vars[key], values=tuple(self.behavior_choices[key]), state='readonly').pack(fill='x')
        native = ttk.LabelFrame(form, text='Local AI', padding=12)
        native.pack(fill='x', pady=(0, 12))
        ttk.Label(native, text='Every message is answered by your installed Claude CLI with your tools, MCP connections, skills and project instructions. Three blocks always hold: no deleting local files or folders, no reading credential or secret files, and no merge or push into master/main. Jira, Confluence and Bitbucket work goes through the bot\'s tool server, so the AI never sees a token, and every external write says who asked.', wraplength=500).pack(fill='x', pady=(6, 8))
        ttk.Label(native, text='Maximum native run time (60–1,800 seconds)').pack(anchor='w', pady=(10, 4))
        ttk.Spinbox(native, from_=60, to=1800, increment=60,
            textvariable=self.behavior_vars['native_timeout_seconds'], width=9).pack(anchor='w')
        ttk.Label(native, text='Project collection or starting folder (optional)').pack(anchor='w', pady=(10, 4))
        native_folder = ttk.Frame(native)
        native_folder.pack(fill='x')
        ttk.Entry(native_folder, textvariable=self.behavior_vars['native_workspace']).pack(side='left', fill='x', expand=True)
        ttk.Button(native_folder, text='Choose folder…', command=self._choose_native_workspace).pack(side='left', padx=(6, 0))
        ttk.Button(native_folder, text='Automatic', command=lambda: self.behavior_vars['native_workspace'].set('')).pack(side='left', padx=(6, 0))
        ttk.Label(native, text='Leave this blank to use the local project collection. The agent finds the relevant repository and follows its testing and authentication instructions. Staging checks must report actual assertions and evidence; missing sign-in or another prerequisite is reported as blocked.', wraplength=500).pack(fill='x', pady=(6, 0))
        permissions = ttk.LabelFrame(form, text='Task permissions', padding=12)
        permissions.pack(fill='x', pady=(0, 12))
        for key, label in (('web_research', 'Search public web'),
                           ('jira_comments', 'Read Jira comments'),
                           ('code_edits', 'Edit files in selected work folders'),
                           ('project_checks', 'Run isolated Python checks'),
                           ('confluence_edits', 'Fill my own rows and sections on Confluence pages'),
                           ('jira_comment_writes', 'Post Jira comments as me'),
                           ('jira_issue_writes', 'Create, update and move Jira tickets as me (never closed, never assigned to me)'),
                           ('pr_reviews', 'Review, comment on and approve pull requests as me (never merge or decline)')):
            ttk.Checkbutton(permissions, text=label, variable=self.behavior_vars[key]).pack(anchor='w', pady=3)
        ttk.Label(permissions, text='In controlled mode, research is enabled by default; optional edits and isolated Python checks require selected work folders below. In native mode, these choices describe the requested task while native access controls the CLI permissions. A staging test does not authorize deployment or publishing changes.', wraplength=500).pack(fill='x', pady=(6, 8))
        scope = ttk.LabelFrame(form, text='When to reply', padding=12)
        scope.pack(fill='x', pady=(0, 12))
        for key, label in (('direct_messages', 'Direct messages'), ('group_mentions', 'Mentions in group and meeting chats'),
                           ('channel_mentions', 'Mentions in approved work channels'),
                           ('discover_channels', 'Find my approved work channels automatically (requires channel access)'),
                           ('general_chat', 'Everyday questions and casual conversation'),
                           ('daily_activity', 'Daily work updates and standups'),
                           ('image_analysis', 'Read and analyze images shared in approved conversations'),
                           ('reactions', 'Use emoji reactions when an acknowledgement fits'),
                           ('selective_replies', 'Choose when to reply, react or stay quiet')):
            ttk.Checkbutton(scope, text=label, variable=self.behavior_vars[key]).pack(anchor='w', pady=3)
        ttk.Label(scope, text='A real @mention gets a written reply. Automatic channel discovery uses Microsoft membership and approved work identities; it needs additional Microsoft permission. Personal and unapproved conversations stay excluded.', wraplength=500).pack(fill='x', pady=(6, 8))
        ttk.Label(scope, text='Previous exchanges to remember in the same conversation (1–10)').pack(anchor='w', pady=(6, 4))
        ttk.Spinbox(scope, from_=1, to=10, textvariable=self.behavior_vars['memory_turns'], width=8).pack(anchor='w')
        ttk.Checkbutton(scope, text='Learn useful context from earlier conversations',
                        variable=self.behavior_vars['conversation_learning']).pack(anchor='w', pady=(12, 4))
        ttk.Label(scope, text='Recalls relevant corrections and project/testing context from the same person and chat beyond recent exchanges, including useful delivered native outcomes. Remembered observations are rechecked before claiming a current result. Existing history retention still applies.', wraplength=500).pack(fill='x')
        learning_actions = ttk.Frame(scope)
        learning_actions.pack(fill='x', pady=(6, 4))
        ttk.Button(learning_actions, text='Review conversation context',
                   command=lambda: self._command('review_learning')).pack(side='left')
        ttk.Button(learning_actions, text='Forget earlier context',
                   command=lambda: self._command('forget_learning')).pack(side='left', padx=6)
        ttk.Checkbutton(scope, text='Send a quick acknowledgement for slow answers', variable=self.behavior_vars['acknowledgement']).pack(anchor='w', pady=(12, 4))
        ttk.Label(scope, text='Acknowledgement style').pack(anchor='w', pady=(4, 4))
        self.acknowledgement_mode_combo = ttk.Combobox(scope, textvariable=self.behavior_vars['acknowledgement_mode'],
            values=tuple(self.behavior_choices['acknowledgement_mode']), state='readonly')
        self.acknowledgement_mode_combo.pack(fill='x')
        self.acknowledgement_help = ttk.Label(scope, text='', wraplength=500)
        self.acknowledgement_help.pack(fill='x', pady=(6, 4))
        self.fixed_acknowledgement_frame = ttk.Frame(scope)
        ttk.Label(self.fixed_acknowledgement_frame, text='Exact text (up to 240 characters)').pack(anchor='w', pady=(4, 4))
        self.acknowledgement_text_entry = ttk.Entry(self.fixed_acknowledgement_frame,
            textvariable=self.behavior_vars['acknowledgement_text'])
        self.acknowledgement_text_entry.pack(fill='x')
        self.behavior_vars['acknowledgement_mode'].trace_add('write', self._update_acknowledgement_mode)
        self._update_acknowledgement_mode()
        ttk.Label(scope, text='Wait before acknowledging (0–60 seconds)').pack(anchor='w', pady=(8, 4))
        ttk.Spinbox(scope, from_=0, to=60, textvariable=self.behavior_vars['acknowledgement_delay'], width=8).pack(anchor='w')
        teaching = ttk.LabelFrame(form, text='Teach your reply style', padding=12)
        teaching.pack(fill='x', pady=(0, 12))
        ttk.Label(teaching, text='Instructions (up to 4,000 characters)', wraplength=500).pack(anchor='w', pady=(0, 4))
        self.behavior_instructions = ScrolledText(teaching, height=5, wrap='word', font=('Segoe UI', 10))
        self.behavior_instructions.pack(fill='x')
        self._watch_behavior_text(self.behavior_instructions)
        ttk.Label(teaching, text='Describe your voice, level of detail and preferred way to clarify questions. These preferences cannot override privacy or invent evidence.', wraplength=500).pack(fill='x', pady=(6, 10))
        ttk.Label(teaching, text='Examples: show an incoming message and the reply you prefer (up to five pairs).', wraplength=500).pack(fill='x', pady=(0, 8))
        self.behavior_examples_frame = ttk.Frame(teaching)
        self.behavior_examples_frame.pack(fill='x')
        self.behavior_examples = []
        self.add_example_button = ttk.Button(teaching, text='Add an example', command=self._add_behavior_example)
        self.add_example_button.pack(anchor='w', pady=(8, 0))
        knowledge = ttk.LabelFrame(form, text='Project knowledge and action folders', padding=12)
        knowledge.pack(fill='x', pady=(0, 12))
        ttk.Label(knowledge, text='Configured project folders (always included)').pack(anchor='w', pady=(0, 4))
        self.configured_folders_text = ScrolledText(knowledge, height=3, wrap='word', font=('Segoe UI', 9), takefocus=True)
        self.configured_folders_text.pack(fill='x', pady=(0, 10))
        self.configured_folders_text.configure(state='disabled')
        self.work_folders_note = ttk.Label(knowledge, text='', wraplength=500)
        self.work_folders_note.pack(fill='x', pady=(0, 6))
        self.work_folders_list = tk.Listbox(knowledge, height=5, exportselection=False, font=('Segoe UI', 9))
        self.work_folders_list.pack(fill='x')
        folder_scroll = ttk.Scrollbar(knowledge, orient='horizontal', command=self.work_folders_list.xview)
        self.work_folders_list.configure(xscrollcommand=folder_scroll.set)
        folder_scroll.pack(fill='x')
        folder_actions = ttk.Frame(knowledge)
        folder_actions.pack(fill='x', pady=(6, 8))
        self.add_folder_button = ttk.Button(folder_actions, text='Add folder…', command=self._add_work_folder)
        self.add_folder_button.pack(side='left')
        self.remove_folder_button = ttk.Button(folder_actions, text='Remove', command=self._remove_work_folder)
        self.remove_folder_button.pack(side='left', padx=6)
        self.behavior_work_folders = []
        self.behavior_fallback_folders = []
        ttk.Label(knowledge, text='Existing configured projects remain readable. Select up to 20 additional work folders for local work context. Controlled-mode edits and checks are limited to these folders; an empty list allows no controlled actions. Native mode follows the selected CLI access and starting folder above.', wraplength=500).pack(fill='x', pady=(0, 8))
        ttk.Label(knowledge, text='Investigations search approved local work, current session activity and configured sources such as Jira and Datadog. Personal files, credentials and raw sessions stay protected. Role and personality instructions cannot grant additional permissions.', wraplength=500).pack(fill='x')
        for variable in self.behavior_vars.values():
            variable.trace_add('write', self._behavior_changed)
        self._render_behavior_state()

    def _update_acknowledgement_mode(self, *args):
        fixed = self.behavior_vars['acknowledgement_mode'].get() == 'Exact text'
        self.fixed_acknowledgement_frame.pack_forget()
        if fixed:
            self.fixed_acknowledgement_frame.pack(fill='x', after=self.acknowledgement_help)
        self.acknowledgement_help.configure(text=(
            'Uses your exact wording when an acknowledgement is needed. It does not confirm that work is finished.' if fixed else
            'Writes a brief acknowledgement suited to the question and your voice, without repeating the same canned phrase. Your exact text is retained for later use.'))

    def _show_learning_review(self, rows):
        """Owner-only local review; never sends or promotes remembered claims."""
        from tkinter.scrolledtext import ScrolledText
        window = getattr(self, 'learning_window', None)
        if window is None or not window.winfo_exists():
            window = self.tk.Toplevel(self.panel or self.root)
            self.learning_window = window
            window.title('Conversation context')
            window.geometry('640x460')
            self.ttk.Label(window, text='Earlier statements available for relevant recall. Each person and chat stays separate; these are not verified project facts. Forget affects future replies and keeps chat history.', wraplength=600, padding=12).pack(fill='x')
            self.learning_text = ScrolledText(window, wrap='word', font=('Segoe UI', 10), padx=12, pady=8)
            self.learning_text.pack(fill='both', expand=True)
            self.ttk.Button(window, text='Forget earlier context',
                            command=lambda: self._command('forget_learning')).pack(anchor='e', padx=12, pady=10)
            if os.name == 'nt' and ICON.exists():
                try:
                    window.iconbitmap(str(ICON))
                except self.tk.TclError:
                    pass
        self.learning_text.configure(state='normal')
        self.learning_text.delete('1.0', 'end')
        if not rows:
            self.learning_text.insert('end', 'No earlier conversation context is available.\n')
        for row in rows:
            sender = display_sender(row.get('sender_name')) or 'Coworker'
            self.learning_text.insert('end', f"{sender} · chat {row['scope']} · {row['created']}\n")
            self.learning_text.insert('end', safe_text(row['content'], 600)+'\n\n')
        self.learning_text.configure(state='disabled')
        window.deiconify()
        window.lift()

    def _load_behavior(self, behavior, fallback_folders):
        self.behavior_loading = True
        try:
            for key, variable in self.behavior_vars.items():
                value = behavior[key]
                if key in self.behavior_choices:
                    value = next(label for label, code in self.behavior_choices[key].items() if code == value)
                variable.set(value)
            self.behavior_instructions.delete('1.0', 'end')
            self.behavior_instructions.insert('1.0', behavior['instructions'])
            self.behavior_instructions.edit_modified(False)
            for item in self.behavior_examples:
                item['frame'].destroy()
            self.behavior_examples = []
            for example in behavior['examples']:
                self._add_behavior_example(example)
            self.add_example_button.configure(state='disabled' if len(self.behavior_examples) >= 5 else 'normal')
            self.behavior_work_folders = list(behavior.get('work_folders', []))
            self.behavior_fallback_folders = list(fallback_folders)
            self._refresh_work_folders()
            self.behavior_draft.load(self._behavior_signature(),
                behavior_revision({'reply_behavior': behavior}),
                self.view.get('behavior_registration') if self.view else None)
        finally:
            self.behavior_loading = False
        self._render_behavior_state()

    def _behavior_signature(self):
        return (tuple((key, variable.get()) for key, variable in sorted(self.behavior_vars.items())),
                self.behavior_instructions.get('1.0', 'end-1c'),
                tuple((item['incoming'].get('1.0', 'end-1c'),
                       item['preferred_reply'].get('1.0', 'end-1c')) for item in self.behavior_examples),
                tuple(self.behavior_work_folders))

    def _watch_behavior_text(self, widget):
        def changed(_event=None):
            if widget.edit_modified():
                widget.edit_modified(False)
                self._behavior_changed()
        widget.bind('<<Modified>>', changed, add='+')

    def _behavior_changed(self, *args):
        if not self.behavior_loading:
            self.behavior_draft.error = ''
            self._render_behavior_state()

    def _render_behavior_state(self):
        if not hasattr(self, 'behavior_save_button') or not hasattr(self, 'behavior_work_folders'):
            return
        view = self.view or {}
        dirty = self.behavior_draft.dirty(self._behavior_signature())
        login = chat_login_active(view)
        enabled = behavior_save_enabled(dirty=dirty, active=bool(view.get('active')),
                                       login=login, saving=self.behavior_draft.saving)
        self.behavior_save_button.configure(state='normal' if enabled else 'disabled')
        self.behavior_discard_button.configure(state='normal' if dirty and not login and not self.behavior_draft.saving else 'disabled')
        conflict = dirty and (self.behavior_draft.revision != view.get('behavior_revision')
                             or self.behavior_draft.registration != view.get('behavior_registration'))
        if self.behavior_draft.saving:
            message = 'Saving reply preferences…'
        elif self.behavior_draft.error:
            message = self.behavior_draft.error
        elif login:
            message = 'Wait for Microsoft sign-in to finish before saving reply behavior.'
        elif conflict:
            message = 'Saved settings changed elsewhere. Discard edits to reload them before saving.'
        elif dirty:
            message = 'Unsaved changes. Save applies them before the next reply, without reconnecting Teams.'
        elif view.get('behavior_reload_error'):
            message = view['behavior_reload_error']
        elif view.get('active') and view.get('applied_behavior_revision') == self.behavior_draft.revision:
            message = 'Saved and active.'
        elif view.get('active'):
            message = 'Saved. The next reply will use these preferences; a reply already in progress keeps its original settings.'
        else:
            message = 'All changes saved. These preferences will be used when replies start.'
        self.behavior_message.configure(text=message)

    def _discard_behavior(self):
        if self.view and not self.behavior_draft.saving and not chat_login_active(self.view):
            self._load_behavior(self.view['settings']['reply_behavior'], self.view.get('work_folders_fallback', []))

    def _save_behavior(self):
        view = self.view or {}
        signature = self._behavior_signature()
        if not behavior_save_enabled(dirty=self.behavior_draft.dirty(signature),
                active=bool(view.get('active')), login=chat_login_active(view),
                saving=self.behavior_draft.saving):
            return
        try:
            preferences = self._collect_behavior()
        except ValueError as error:
            self.behavior_draft.failed(str(error))
            self._render_behavior_state()
            return
        self.behavior_draft.begin(signature)
        payload = {'preferences': preferences, 'signature': signature,
                   'expected_registration': self.behavior_draft.registration,
                   'expected_revision': self.behavior_draft.revision}
        if not self._command('save_behavior', payload):
            self.behavior_draft.failed('Another settings action is pending. Please try saving again.')
        self._render_behavior_state()

    def _add_behavior_example(self, example=None):
        from tkinter.scrolledtext import ScrolledText
        if len(self.behavior_examples) >= 5:
            return
        ttk = self.ttk
        frame = ttk.LabelFrame(self.behavior_examples_frame, text='Example', padding=8)
        frame.pack(fill='x', pady=(0, 8))
        ttk.Label(frame, text='Incoming message (up to 1,000 characters)').pack(anchor='w')
        incoming = ScrolledText(frame, height=2, wrap='word', font=('Segoe UI', 10))
        incoming.pack(fill='x', pady=(4, 8))
        self._watch_behavior_text(incoming)
        ttk.Label(frame, text='Preferred reply (up to 2,000 characters)').pack(anchor='w')
        reply = ScrolledText(frame, height=3, wrap='word', font=('Segoe UI', 10))
        reply.pack(fill='x', pady=(4, 6))
        self._watch_behavior_text(reply)
        item = {'frame': frame, 'incoming': incoming, 'preferred_reply': reply}
        self.behavior_examples.append(item)
        ttk.Button(frame, text='Remove example', command=lambda: self._remove_behavior_example(item)).pack(anchor='w')
        if example:
            incoming.insert('1.0', example['incoming'])
            reply.insert('1.0', example['preferred_reply'])
        incoming.edit_modified(False)
        reply.edit_modified(False)
        self.add_example_button.configure(state='disabled' if len(self.behavior_examples) >= 5 else 'normal')
        self._behavior_changed()

    def _remove_behavior_example(self, item):
        self.behavior_examples.remove(item)
        item['frame'].destroy()
        self.add_example_button.configure(state='normal')
        self._behavior_changed()

    def _refresh_work_folders(self):
        custom = bool(self.behavior_work_folders)
        self.configured_folders_text.configure(state='normal')
        self.configured_folders_text.delete('1.0', 'end')
        self.configured_folders_text.insert('1.0', '\n'.join(self.behavior_fallback_folders) or 'No configured project folders.')
        self.configured_folders_text.configure(state='disabled')
        self.work_folders_list.delete(0, 'end')
        for folder in self.behavior_work_folders:
            self.work_folders_list.insert('end', folder)
        self.work_folders_note.configure(text='Additional work folders (optional)')
        self.remove_folder_button.configure(state='normal' if custom else 'disabled')
        self.add_folder_button.configure(state='disabled' if len(self.behavior_work_folders) >= 20 else 'normal')
        self._behavior_changed()

    def _add_work_folder(self):
        from tkinter import filedialog
        if len(self.behavior_work_folders) >= 20:
            return
        folder = filedialog.askdirectory(parent=self.panel, title='Choose a project work folder', mustexist=True)
        if folder and folder.casefold() not in {value.casefold() for value in self.behavior_work_folders}:
            self.behavior_work_folders.append(folder)
            self._refresh_work_folders()

    def _choose_native_workspace(self):
        from tkinter import filedialog
        folder = filedialog.askdirectory(parent=self.panel, title='Choose a project collection or starting folder', mustexist=True)
        if folder:
            self.behavior_vars['native_workspace'].set(folder)

    def _remove_work_folder(self):
        selected = self.work_folders_list.curselection()
        if selected and self.behavior_work_folders:
            self.behavior_work_folders.pop(selected[0])
            self._refresh_work_folders()

    def _collect_behavior(self):
        values = {key: variable.get() for key, variable in self.behavior_vars.items()}
        for key, choices in self.behavior_choices.items():
            if values[key] not in choices:
                raise ValueError('Choose one of the listed reply styles.')
            values[key] = choices[values[key]]
        try:
            for key in ('acknowledgement_delay', 'memory_turns', 'native_timeout_seconds'):
                values[key] = int(values[key])
        except ValueError:
            raise ValueError('Use whole numbers for reply timing, native run limit and conversation memory.') from None
        values['instructions'] = self.behavior_instructions.get('1.0', 'end-1c')
        values['examples'] = []
        for item in self.behavior_examples:
            incoming = item['incoming'].get('1.0', 'end-1c')
            reply = item['preferred_reply'].get('1.0', 'end-1c')
            if incoming.strip() or reply.strip():
                if not incoming.strip() or not reply.strip():
                    raise ValueError('Each example needs both an incoming message and a preferred reply.')
                values['examples'].append({'incoming': incoming, 'preferred_reply': reply})
        values['work_folders'] = list(self.behavior_work_folders)
        return normalized_reply_behavior({'reply_behavior': values})

    def _save_settings(self):
        if self.behavior_draft.saving:
            return
        try:
            values = {key: variable.get() for key, variable in self.settings.items()}
            if 'companion_style' in values:
                values['companion_style'] = {'3D':'3d', 'Classic':'classic'}.get(values['companion_style'], values['companion_style'])
            values['reply_behavior'] = self._collect_behavior()
            values['_behavior_signature'] = self._behavior_signature()
        except ValueError as error:
            self.settings_message.configure(text=str(error))
            self.behavior_message.configure(text=str(error))
            return
        self.behavior_draft.begin(values['_behavior_signature'])
        if not self._command('save', values):
            self.behavior_draft.failed('Another settings action is pending. Please try saving again.')
        self._render_behavior_state()

    def _choose_character(self):
        code = character_code(self.settings['companion_style'].get(), strict=True)
        if not self._command('save_character', code):
            self.settings_message.configure(text='Another settings action is pending. Please choose your character again.')

    def _open_setup(self):
        if not self.view or self.view['active'] or self.view.get('login_active'):
            return
        if self.setup_window is not None and self.setup_window.winfo_exists():
            self.setup_window.lift()
            return
        from .onboarding import SetupWizard
        window = self.tk.Toplevel(self.root)
        self.setup_window = window
        controller = DesktopController(self.queue.controller.path)
        def complete(resume_replies):
            controller.close()
            window.destroy()
            self.setup_window = None
            self.settings_loaded = False
            self.queue.submit('start' if resume_replies else 'snapshot')
        SetupWizard(window, controller, complete)

    def _update_relay_fields(self, *args):
        manual = self.settings['mode'].get() == 'manual'
        self.automatic_relay_note.pack_forget()
        self.manual_relay_frame.pack_forget()
        (self.manual_relay_frame if manual else self.automatic_relay_note).pack(fill='x')

    def _update_advanced_fields(self):
        if self.advanced_open.get():
            self.advanced_frame.pack(fill='x')
        else:
            self.advanced_frame.pack_forget()

    def copy_diagnostics(self):
        diagnostics = self.view.get('diagnostics', '') if self.view else ''
        self.root.clipboard_clear()
        self.root.clipboard_append(diagnostics)

    def _show_activation(self):
        from tkinter.scrolledtext import ScrolledText
        self._dismiss_activation()
        tk, ttk = self.tk, self.ttk
        window = self.activation_window = tk.Toplevel(self.root)
        window.withdraw()
        window.title('Teams connection')
        if os.name == 'nt':
            try:
                window.iconbitmap(str(ICON))
            except tk.TclError:
                pass
        window.protocol('WM_DELETE_WINDOW', self._dismiss_activation)
        window.bind('<Escape>', lambda event: self._dismiss_activation())
        self.activation_geometry = self.activation_applied = None
        self.activation_desired=(int(460*self.scale),int(300*self.scale))
        frame = ttk.Frame(window, padding=20)
        frame.pack(fill='both', expand=True)
        self.activation_label = ttk.Label(frame, text='Connecting Teams…', font=('Segoe UI', 12, 'bold'), wraplength=420)
        self.activation_label.pack(anchor='w', pady=(0, 4))
        # Status line for the companion's speech when the bubble has no room beside this panel.
        self.activation_note = ttk.Label(frame, text='', wraplength=420)
        self.activation_note.pack(anchor='w', pady=(0, 8))
        self.activation_progress = ttk.Progressbar(frame, mode='indeterminate')
        self.activation_progress.pack(fill='x', pady=(0, 10))
        self.activation_progress.start(16)
        self.activation_running = True
        self.activation_started = self.clock()
        self.activation_details = ScrolledText(frame, height=6, wrap='word', font=('Segoe UI', 9),
                                               bg='#ffffff', fg='#202339', takefocus=True)
        self.activation_details.pack(fill='both', expand=True, pady=(0, 12))
        self.activation_details.insert('end', 'Starting the local connection. You can hide this window while it works.')
        self.activation_details.configure(state='disabled')
        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        ttk.Button(actions, text='View connection', command=lambda: self.show_panel('Connection')).pack(side='left')
        ttk.Button(actions, text='Settings', command=lambda: self.show_panel('Settings')).pack(side='left', padx=6)
        ttk.Button(actions, text='Hide', command=self._dismiss_activation).pack(side='right')
        self.activation_signature = None
        # Beside the character, never over it or its bubble; re-placed on resize and character moves.
        self._anchor_notification()
        window.deiconify()
        window.bind('<Configure>', lambda event: event.widget is window and self.root.after_idle(self._anchor_notification))

    def _dismiss_activation(self):
        self._cancel('activation_close_job')
        if self.activation_window is not None:
            self.activation_progress.stop()
            self.activation_running = False
            self.activation_window.destroy()
            self.activation_window = None
            self._anchor_notification()     # the bubble may return to its preferred side
        self.activation_signature = None

    def _activation_error(self, message, heading='The connection needs attention'):
        if self.activation_window is None:
            return
        self._cancel('activation_close_job')
        self.activation_progress.stop()
        self.activation_running = False
        self.activation_label.configure(text=heading)
        self.activation_details.configure(state='normal')
        self.activation_details.delete('1.0', 'end')
        self.activation_details.insert('end', message+'\n\nOpen Settings to check the connection and Microsoft sign-in.')
        self.activation_details.configure(state='disabled')

    def _update_activation(self, view):
        if self.activation_window is None:
            return
        diagnostics = view.get('diagnostics', 'Waiting for a connection update.')
        if diagnostics != self.activation_signature:
            self.activation_signature = diagnostics
            self.activation_details.configure(state='normal')
            self.activation_details.delete('1.0', 'end')
            self.activation_details.insert('end', diagnostics)
            self.activation_details.configure(state='disabled')
        if view.get('connection_failed') or view['label'] == 'Could not start' or view['error']:
            heading = view.get('connection_phase', 'The connection needs attention') if view.get('connection_failed') else 'The connection needs attention'
            self._activation_error(view['error'] or view['bubble'], heading)
        elif view['label'] in ('Listening', 'Working') and view['active'] and view['fresh']:
            self.activation_label.configure(text='Connected')
            self.activation_progress.stop()
            self.activation_running = False
            if self.activation_close_job is None:
                self.activation_close_job = self.root.after(2000, self._activation_finished)
        elif not view['active'] and self.clock()-self.activation_started >= 5:
            self._activation_error('Replies are paused. Choose Start replies when you are ready.')
        else:
            self._cancel('activation_close_job')
            self.activation_label.configure(text=view.get('connection_phase', view['label']) if view['active'] else 'Starting the local connection…')
            if not self.activation_running:
                self.activation_progress.start(16)
                self.activation_running = True

    def _activation_finished(self):
        self.activation_close_job = None
        self._dismiss_activation()

    def _set_topmost(self, enabled):
        self.root.attributes('-topmost', enabled)
        self.notification_window.attributes('-topmost', enabled)

    def quit(self):
        if not self.quitting:
            self.quitting = True
            self._stop_visuals()
            self.status.configure(text='Stopping…')
            if not self.queue.submit('quit'):
                self.quitting = False
                self._start_animation()
                self._presence_tick()


def desktop_arguments(argv=None):
    parser = argparse.ArgumentParser(description='Small Teams desktop companion with local conversation history')
    parser.add_argument('--config', type=Path, default=private_root() / 'config.json')
    parser.add_argument('--resume-replies', action='store_true', help='Explicitly resume replies after the desktop opens')
    return parser.parse_args(argv)


def main(argv=None):
    args = desktop_arguments(argv)
    if os.name != 'nt':
        print('The desktop companion requires Windows and Python with Tk.', file=sys.stderr)
        return 1
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
        set_taskbar_identity()
        import tkinter as tk
        from .state import InstanceLock
        from teams_reply import protect_directory
        protect_directory(args.config.parent)
        with InstanceLock(args.config.parent / 'desktop.lock'):
            root = tk.Tk()
            controller = DesktopController(args.config, install_organization=True)
            try:
                from .onboarding import SetupWizard, needs_setup
                try: setup_config = controller._config()
                except FileNotFoundError: setup_config = {}
                def launch(resume_replies):
                    Companion(root, controller, resume_replies=resume_replies)
                if needs_setup(setup_config):
                    SetupWizard(root, controller, launch)
                else:
                    launch(args.resume_replies)
                root.mainloop()
            finally:
                controller.close()
        return 0
    except (OSError, ValueError, RuntimeError, StateError):
        print('Could not open the companion. Check local setup or an already-open companion.', file=sys.stderr)
        return 1
