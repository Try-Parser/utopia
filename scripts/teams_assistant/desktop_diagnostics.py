"""Read-only, content-free connection diagnostics for the desktop panel."""
from contextlib import closing
from datetime import datetime
import math
from pathlib import Path
import sqlite3
import uuid

from .privacy import WITHHELD, blocks_request, contains_sensitive_material


PHASE_LABELS = {
    'starting': 'Starting replies', 'sign_in': 'Checking Microsoft sign-in',
    'receiver': 'Opening the local connection', 'relay': 'Connecting the secure relay',
    'subscriptions': 'Setting up Teams notifications', 'listening': 'Listening for Teams messages',
    'answering': 'Preparing a reply', 'disconnected': 'Connection interrupted',
    'reconnecting': 'Reconnecting', 'recovering': 'Checking for missed messages',
    'authentication_required': 'Microsoft sign-in needs attention',
    'auth_required': 'Microsoft sign-in needs attention',
    'failed': 'Connection needs attention', 'stopped': 'Replies paused',
}


def phase_label(status):
    """Only fixed labels reach the UI, never arbitrary exception or log text."""
    if not isinstance(status, dict):
        return 'Waiting for a connection report'
    phase = status.get('phase', status.get('state'))
    return PHASE_LABELS.get(phase, 'Waiting for a connection report') if isinstance(phase, str) else 'Waiting for a connection report'


def safe_text(value, limit=6000):
    """Never redisplay withheld questions or credential material from old rows."""
    value = str(value or '')[:limit]
    if value == WITHHELD or blocks_request(value) or contains_sensitive_material(value):
        return 'Private information withheld.'
    return ''.join(c for c in value if c in '\n\t' or ord(c) >= 32)


def retry_reason(text):
    """Short plain reason: the fixed ProviderError detail in parentheses, else the generic lead."""
    text = ' '.join(safe_text(text, 200).split())
    if not text or text == 'Private information withheld.':
        return ''
    start, end = text.find('('), text.rfind(')')
    reason = text[start+1:end] if 0 <= start < end else text.split(';')[0]
    return reason.strip().rstrip('.').strip()


def retry_time(value):
    """Local HH:MM for a stored epoch retry time; empty when missing or invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return ''
    try:
        return datetime.fromtimestamp(value).strftime('%H:%M')
    except (OverflowError, OSError, ValueError):
        return ''


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else 0


def _time(value):
    try:
        if not isinstance(value, str) or len(value) > 80:
            return None
        at = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return at if at.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def read_counts(path, kind, *, totals_only=False):
    if not path.is_file():
        return {}, False
    if path.is_symlink():
        return {}, True
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
            db.execute('PRAGMA query_only=ON')
            if kind == 'notifications':
                states = dict(db.execute("SELECT state,count(*) FROM subscriptions WHERE state IN ('active','new','creating','renewing','uncertain','rotating','retired') GROUP BY state"))
                states['inbox'] = db.execute('SELECT count(*) FROM inbox').fetchone()[0]
                states['failed'] = db.execute("SELECT count(*) FROM subscriptions WHERE state!='retired' AND last_error IS NOT NULL").fetchone()[0]
            else:
                states = dict(db.execute("SELECT state,count(*) FROM messages WHERE state IN ('queued','generating','prepared','sending','sent','uncertain','draft','ignored','rejected') GROUP BY state"))
                if totals_only:
                    return states, False
                progress = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='progress'").fetchone()
                states['progress_held'] = (db.execute("SELECT count(*) FROM messages m JOIN progress p ON p.message_key=m.key WHERE m.state='prepared' AND p.state IN ('sending','uncertain')").fetchone()[0] if progress else 0)
                columns = {row[1] for row in db.execute('PRAGMA table_info(messages)')}
                if {'attempts', 'last_error'} <= columns:
                    failing = "FROM messages WHERE state='queued' AND attempts>0 AND coalesce(last_error,'')!=''"
                    states['retrying'] = db.execute('SELECT count(*) '+failing).fetchone()[0]
                    latest = db.execute('SELECT substr(last_error,1,200) '+failing+' ORDER BY '+
                                        ('updated' if 'updated' in columns else 'created')+' DESC LIMIT 1').fetchone()
                    states['retry_reason'] = retry_reason(latest[0]) if latest else ''
        return states, False
    except (sqlite3.Error, OSError, ValueError):
        return {}, True


def read_diagnostics(state_dir, status, now, worker_alive, mode):
    """Project bounded status metadata and SQL counts, never message contents."""
    status = status if isinstance(status, dict) else {}
    state_dir = Path(state_dir)
    notification, notice_error = read_counts(state_dir/'notifications.sqlite3', 'notifications')
    replies, reply_error = read_counts(state_dir/'delivery.sqlite3', 'replies')
    lines = ['Connection: Webhooks · '+('Automatic relay' if mode == 'automatic' else 'Manual relay'),
             'Status: '+(phase_label(status) if worker_alive else 'Replies paused'),
             'Worker: '+('Running' if worker_alive else 'Stopped')]
    report = _time(status.get('at'))
    if worker_alive and report:
        age = max(0, int(_number(now)-report.timestamp()))
        lines.append(f'Last worker report: {age} seconds ago')
    else:
        lines.append('Last worker report: Waiting for the active worker' if worker_alive else 'Last worker report: No active worker')
    pending = sum(notification.get(k, 0) for k in ('new','creating','renewing','uncertain','rotating'))
    label = 'Subscriptions' if worker_alive else 'Retained subscription records'
    lines += [f"{label}: {notification.get('active',0)} active · {pending} pending · {notification.get('failed',0)} need attention",
              f"Queued notifications: {notification.get('inbox',0)}", '', 'Reply delivery',
              f"Waiting: {replies.get('queued',0)} · Preparing: {replies.get('generating',0)} · Sending: {replies.get('sending',0)}",
              f"Ready: {max(0,replies.get('prepared',0)-replies.get('progress_held',0))} · Sent: {replies.get('sent',0)} · Drafts: {replies.get('draft',0)}",
              f"Held for delivery review: {replies.get('uncertain',0)+replies.get('progress_held',0)}"]
    if replies.get('retrying'):
        lines.append(f"Retrying after failed answers: {replies['retrying']}")
        if replies.get('retry_reason'):
            lines.append('Latest failure: '+replies['retry_reason'])
    recovery = status.get('recovery')
    if worker_alive and isinstance(recovery, dict):
        lines += ['', 'Recovery', f"Reconnect attempts: {int(_number(recovery.get('attempts')))}"]
        retry = _number(recovery.get('next_attempt'))
        if retry > _number(now):
            lines.append(f'Next retry: in {math.ceil(retry-_number(now))} seconds')
        recovered = _time(recovery.get('last_recovered_at'))
        if recovered:
            lines.append('Last missed-message check: '+recovered.astimezone().strftime('%H:%M:%S'))
    events = status.get('events')
    if isinstance(events, list):
        entries = []
        for event in events[-40:]:
            if not isinstance(event, dict):
                continue
            code, at = event.get('phase'), _time(event.get('at'))
            if isinstance(code, str) and code in PHASE_LABELS and at:
                entries.append(at.astimezone().strftime('%H:%M:%S')+'  '+PHASE_LABELS[code])
        if entries:
            lines += ['', 'Recent connection activity' if worker_alive else 'Previous connection activity', *entries]
    if notice_error or reply_error:
        lines += ['', 'Some local diagnostics are temporarily unavailable.']
    lines += ['', 'Diagnostics include connection metadata and counts. Message contents and credentials are excluded.']
    return '\n'.join(lines)


STATES = {
    'queued': 'Waiting', 'generating': 'Looking for an answer',
    'prepared': 'Ready to send', 'draft': 'Draft (not sent)', 'sending': 'Sending',
    'sent': 'Sent', 'uncertain': 'Delivery unknown — not resent',
    'ignored': 'Skipped', 'rejected': 'Not sent',
}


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
                                                                                              and row['last_error'].startswith(('Native ', 'Unconfirmed claims ', 'Tool-free fallback')))
                        else STATES.get(r[3], 'Unknown state'))
        history.append(row)
    return history


def retrying_generation(row):
    """A queued row that already failed generation, as opposed to a first attempt."""
    return row.get('raw_state') == 'queued' and (row.get('attempts') or 0) > 0 and bool(row.get('last_error'))


def active_history_row(history):
    for row in history:
        held = row['raw_state'] == 'prepared' and row.get('progress_state') in ('sending', 'uncertain')
        if not held and row['raw_state'] in ('queued', 'generating', 'prepared', 'sending'):
            return row
    return None
