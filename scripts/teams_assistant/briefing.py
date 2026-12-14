"""Proactive owner briefings and the offline-gap report (Jarvis design rev 2 sections 0 and 1; ATTACK-1 M2, M3, M6, L1).

Triggers, on the worker main thread only when both answer lanes are idle and nothing is queued:
- A (morning): the first eligible pass on a local date at or after 07:00, once catch-up finished.
- B (someone needs him): a coworker row created since the last briefing attempt of any kind is Not sent (rejected or
  draft) and 10+ minutes old, and the last B attempt is 60+ minutes old.
- C (offline gap): the worker started 30+ minutes after the last one stopped (record_offline_gap), once caught up.
  Its lead line names the newest gap; an earlier unreported gap only widens the read window ('since').
Caught up = this pass saw the runtime running with pending_recovery == 0 and pending_events == 0; any other pass (a
start, a wake, a relay reconnect) means not caught up, so A and C wait for the catch-up to finish.

Each attempt is its own row (INSERT OR IGNORE by slot key, source_id = key, route inbox): a failure rejects it with its
reason and that slot is never retried. The briefing goes only to the remembered owner chat after a fresh check that it
is still his private chat; never a fallback chat. Setting reply_behavior.owner_briefings (default on) turns A, B, C off.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .formatting import canonical_reply, timestamp, utc
from .graph import ApiError
from .lessons import hidden_characters
from .privacy import contains_sensitive_material, refresh_known_secrets
from . import engine_rows, owner_inbox, voice_intake

SETTING = 'owner_briefings'
GAP_KEY = 'offline_gap'
GAP_MINIMUM = 1800
MORNING_HOUR = 7
WAITING_SECONDS = 600
B_SPACING = 3600
STARTED = 'Briefing started; not finished and not retried'
NOT_CONFIRMED = 'Owner chat not confirmed as private; no briefing sent'
HELD = 'Briefing held after its privacy check; nothing sent'
SECRET = 'Briefing held: it contained a credential value; nothing sent'
UNAVAILABLE = 'Briefing could not be written; not retried'
MERGED = 'Merged into the offline summary'
FIND_SECONDS = 300   # A missing owner chat is searched for at the first pass, then at most every five minutes.
FIND_LOG = {'found': 'Owner private chat found from Teams; voice and briefings can use it.',
            'none': 'Owner private chat not found: no 1:1 chat holds only this account and one of its other accounts.',
            'several': 'Owner private chat not chosen: more than one 1:1 chat matches; nothing remembered.',
            'unavailable': 'Owner private chat search failed: Teams did not answer; it is searched again later.'}
BRIEF_QUESTION = ('Brief the owner on the messages other people sent him since {since}: who wrote, what they need, and '
                  'which are answered and which are still waiting.')
HOW = {'quit': 'Quit', 'pause': 'Pause'}
UNSAID = 'the app stopped without saying why'


def _iso(epoch):
    return utc(datetime.fromtimestamp(epoch, timezone.utc))


def _local(text):
    return timestamp(text).astimezone().strftime('%Y-%m-%d %H:%M')


def record_offline_gap(root, store, started_at):
    """Section 0 (b): read the previous status.json before it is overwritten; store offline_gap when 30+ minutes.

    Never raises: an unreadable file or store only means no gap report.
    """
    try:
        return _record_offline_gap(root, store, started_at)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None


def _record_offline_gap(root, store, started_at):
    path = Path(root) / 'status.json'
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
            return None
        old = json.loads(path.read_text(encoding='utf-8'))
        written = path.stat().st_mtime
    except (OSError, ValueError):
        return None
    if not isinstance(old, dict):
        return None
    try:
        stopped = timestamp(old['stopped_at']).timestamp() if isinstance(old.get('stopped_at'), str) else written
        start = timestamp(started_at).timestamp()
    except (ValueError, TypeError):
        return None
    if start - stopped < GAP_MINIMUM:
        return None
    how = HOW.get(old.get('stopped_by'), UNSAID)
    try:
        earlier = json.loads(store.get_meta(GAP_KEY) or 'null')
    except ValueError:
        earlier = None
    since = earlier['since'] if isinstance(earlier, dict) and isinstance(earlier.get('since'), str) else _iso(stopped)
    value = json.dumps({'since': since, 'from': _iso(stopped), 'to': _iso(start), 'how': how}, sort_keys=True)
    with store.db:
        store.db.execute('INSERT INTO metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (GAP_KEY, value))
    return value


def _gap(store):
    try:
        value = json.loads(store.get_meta(GAP_KEY) or 'null')
        if isinstance(value, dict) and set(value) == {'since', 'from', 'to', 'how'} and all(isinstance(v, str) for v in value.values()):
            timestamp(value['since']), timestamp(value['from']), timestamp(value['to'])
            return value
    except (ValueError, TypeError):
        pass
    return None


class Briefings:
    def __init__(self, assistant):
        self.assistant = assistant
        self.caught_up = False
        self.find_at = self.find_outcome = None

    def find_owner_chat(self, now):
        """Worker start and later passes with no remembered owner chat: fresh Graph search, at most every FIND_SECONDS."""
        a = self.assistant
        if a.user is None or owner_inbox.owner_chat(a.store) is not None:
            return None
        if self.find_at is not None and now - self.find_at < FIND_SECONDS:
            return None
        self.find_at = now
        outcome = owner_inbox.find_owner_chat(a)
        if outcome != self.find_outcome:
            print('Teams assistant: ' + FIND_LOG[outcome], flush=True)   # One line per outcome change, no ids.
        self.find_outcome = outcome
        return outcome

    def _owners(self):
        a = self.assistant
        return {a.user, *a.behavior.get('native_owner_user_ids', ())} - {None}

    def _last(self, pattern):
        row = self.assistant.store.db.execute("SELECT max(created) FROM messages WHERE source_id LIKE ?", (pattern,)).fetchone()
        return row[0] if row and row[0] else None

    def step(self, status, now):
        """One worker pass; returns the attempted slot key or None."""
        a = self.assistant
        self.caught_up = (isinstance(status, dict) and status.get('state') == 'running'   # L1: this pass's own status.
                          and status.get('pending_recovery') == 0 and status.get('pending_events') == 0)
        if not a.behavior.get(SETTING, True) or a.user is None:
            return None
        if a.lanes.jobs or a.lanes.waiting or a.store.pending(1):
            return None
        chat = owner_inbox.owner_chat(a.store)
        if chat is None:
            return None
        due = self._due(now, chat)
        if due is None:
            return None
        key, since, lead, gap = due
        self._attempt(chat, key, since, lead, now)
        if gap:
            with a.store.db:
                a.store.db.execute('DELETE FROM metadata WHERE key=?', (GAP_KEY,))   # Cleared once its row settled.
        return key

    def _due(self, now, chat):
        store = self.assistant.store
        local = datetime.fromtimestamp(now).astimezone()
        morning = 'briefing:%s:A' % local.date().isoformat()
        last_any = self._last('briefing:%')
        gap = _gap(store)
        if gap is not None and self.caught_up:
            if local.hour >= MORNING_HOUR:   # The same date's morning slot is merged into this one.
                engine_rows.insert(store, morning, 'chat:' + chat['chat_id'], {'kind': 'chat', 'chat_id': chat['chat_id']},
                                   self.assistant.user, state='rejected', last_error=MERGED)
            lead = 'I was offline from %s to %s (%s).' % (_local(gap['from']), _local(gap['to']), gap['how'])
            return 'briefing:offline:' + gap['to'], gap['since'], lead, True
        if self.caught_up and local.hour >= MORNING_HOUR and store.get(morning) is None:
            return morning, last_any, '', False
        last_b = self._last('briefing:%:B:%')
        if last_b is not None and now - timestamp(last_b).timestamp() < B_SPACING:
            return None
        owners = tuple(self._owners())
        floor = last_any or _iso(now - 86400)   # M1: rows an A, B or C attempt already read never start a B.
        waiting = store.db.execute(
            '''SELECT 1 FROM messages WHERE created>? AND created<=? AND state IN ('rejected','draft') AND question<>''
               AND source_id NOT LIKE 'briefing:%' AND source_id NOT LIKE 'voice:%' AND source_id NOT LIKE 'owner-send:%'
               AND sender NOT IN (''' + ','.join('?' * len(owners)) + ') LIMIT 1',
            (floor, _iso(now - WAITING_SECONDS), *owners)).fetchone()
        if waiting is None:
            return None
        return 'briefing:%s:B:%02d' % (local.date().isoformat(), local.hour), last_any, '', False

    def _attempt(self, chat, key, since, lead, now):
        a, store = self.assistant, self.assistant.store
        conversation, destination = 'chat:' + chat['chat_id'], {'kind': 'chat', 'chat_id': chat['chat_id']}
        if not engine_rows.insert(store, key, conversation, destination, a.user, state='rejected', last_error=STARTED):
            return   # M3: this slot was already attempted.
        try:
            reason = self._compose_and_send(chat, key, since, lead, now)
        except ApiError as error:
            reason = None if error.uncertain else 'Teams delivery failed' + (f' ({error.status})' if error.status else '')
        except Exception:
            reason = UNAVAILABLE
        if reason is not None and store.get(key)['state'] != 'uncertain':
            store.update(key, 'rejected', next_attempt=0, last_error=reason)

    def _compose_and_send(self, chat, key, since, lead, now):
        a = self.assistant
        fresh = a.graph.get_chat(chat['chat_id'])
        allowed = a._trusted_members(chat['chat_id'], refresh=True)
        if not (isinstance(fresh, dict) and fresh.get('id') == chat['chat_id'] and owner_inbox.owner_private_chat(
                fresh, allowed, chat['alias'], a.user, a.behavior.get('native_owner_user_ids', ()))):
            return NOT_CONFIRMED
        window = since or _iso(now - 86400)
        inbox = owner_inbox.checked(owner_inbox.recent(a.store, self._owners(), _iso(now), 'chat:' + chat['chat_id'], since=window))
        question = BRIEF_QUESTION.format(since=_local(window))
        result = a.ai.answer_without_tools(question, (), inbox_messages=inbox)
        answer = tuple(result)[0]
        reply = answer.get('reply') if isinstance(answer, dict) else None
        body = canonical_reply(reply.strip()) if isinstance(reply, str) else ''
        if not body or len(body) > 4000:
            return UNAVAILABLE
        unknown = self._unknown_sends(window)
        text = '\n\n'.join(part for part in (lead, body, unknown) if part)
        refresh_known_secrets()
        if contains_sensitive_material(text):
            return SECRET
        if hidden_characters(text.replace('\n', ' ')):
            return HELD
        reviewer = getattr(a.ai, 'review_reply_privacy', None)
        if callable(reviewer):
            verdict = reviewer(question, text, (), owner_inbox=True)
            if (verdict.get('safe') if isinstance(verdict, dict) else verdict) is not True:
                return HELD
        engine_rows.post(a.store, a.graph, key, chat['chat_id'], text)
        return None

    def _unknown_sends(self, since):
        """L5: approved sends whose outcome stayed unknown are reported, never resent."""
        count = self.assistant.store.db.execute(   # L2: settled unknown inside the window, whenever it was created.
            "SELECT count(*) FROM messages WHERE source_id LIKE 'owner-send:%' AND updated>=? AND last_error=?",
            (timestamp(since).timestamp(), engine_rows.UNKNOWN_OUTCOME)).fetchone()[0]
        return (f'Outcome unknown for {count} message(s) you approved to send; they were not sent again.' if count else '')


def worker_pass(briefings, status):
    """Every worker pass, main thread: find a missing owner chat, queue voice requests, then at most one briefing."""
    assistant = briefings.assistant
    for name, step, message in (('owner_chat', lambda: briefings.find_owner_chat(assistant.clock()), 'Owner chat search unavailable'),
                                ('voice', lambda: voice_intake.ingest_requests(assistant), 'Voice requests unavailable'),
                                ('briefing', lambda: briefings.step(status, assistant.clock()), 'Owner briefing unavailable')):
        try:
            step()
            assistant.errors.pop(name, None)
        except Exception:
            assistant._error(name, message)
