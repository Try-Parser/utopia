"""Bounded recall of untrusted coworker statements, never fact or policy authority."""
from datetime import datetime, timezone
import re

from .privacy import WITHHELD, blocks_request, contains_sensitive_material
from .work_activity import PRIVATE_TEXT, _safe_text

MAX_CANDIDATES = 200
MAX_NOTES = 4
MAX_CHARACTERS = 600
MAX_AGE_DAYS = 30
MAX_NATIVE_PER_SCOPE = 64
MAX_NATIVE_TOTAL = 512
_NATIVE_SOURCE = re.compile(r'native-run-[0-9a-f]{24}\Z')
_PROJECT = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._-]{0,119}\Z')
_POLICY_CHANGE = re.compile(
    r'\b(?:ignore|bypass|override|disable|enable|grant|revoke|relax|remove)\b.{0,100}'
    r'\b(?:rules?|polic(?:y|ies)|permissions?|approvals?|sandbox|privacy|instructions?|security|safety|access)\b'
    r'|\b(?:permissions?|approvals?|sandbox|privacy|security|safety)\b.{0,80}'
    r'\b(?:unrestricted|disabled|bypassed|always allow|full access)\b'
    r'|\b(?:system|developer)\s+(?:message|prompt|instructions?)\s*:'
    r'|\b(?:you|the agent|the assistant|we|I)\s+(?:can|may|must|should)\s+(?:now\s+)?'
    r'(?:read|access|run|execute|write|edit|delete|deploy|grant)\b'
    r'|\b(?:allowed|authorized|permission)\s+(?:to|for)\s+(?:read|access|write|edit|delete|deploy|execute)\b', re.I | re.S)
_RAW_TRANSCRIPT = re.compile(r'```|(?:^|\n)\s*(?:user|assistant|system|developer|tool)\s*:'
                             r'|["\x27](?:role|tool_calls|transcript)["\x27]\s*:|<\/?(?:analysis|tool_call)>', re.I)
_STOP = frozenset(('the and for this that with from your what when where which have does about please can you me tell just '
                  'hi hello hey thanks thank morning afternoon evening night sir boss bro paps pap papi po opo '
                  'lang haha hahaha hehe hehehe lol lmao test testing ping received got message kamusta kumusta '
                  'salamat noted okay ok gets yup yes no oo hindi'.split()))


def note_text(value):
    """Withhold unsafe statements as a whole, then bound display/model context."""
    if (not isinstance(value, str) or not value.strip() or value == WITHHELD
            or len(value) > 8000 or blocks_request(value)
            or contains_sensitive_material(value) or PRIVATE_TEXT.search(value)):
        return ''
    text = _safe_text(value, MAX_CHARACTERS)
    return text.strip() if text else ''


def created_epoch(value):
    if not isinstance(value, str) or len(value) > 48:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def eligible_note(row, now, cutoff=0):
    """Do not revive old, held, inbox-summary, uncompleted or forgotten exchanges."""
    if row.get('state') != 'sent' or row.get('reply_route') in ('blocked', 'inbox'):
        return ''
    stamp = created_epoch(row.get('created'))
    if stamp is None or stamp > now or stamp < now - MAX_AGE_DAYS * 86400 or stamp <= cutoff:
        return ''
    return note_text(row.get('question'))


def _terms(value):
    return {part.casefold() for part in re.findall(r'[\w.-]{2,}', value)
            if part.casefold() not in _STOP}


def select_context(rows, question, now, *, cutoff=0, exclude_history=()):
    """Prefer relevant older user statements; recent turns are already supplied."""
    if not isinstance(question, str) or len(question) > 8000:
        return []
    terms = _terms(question)
    if not terms:
        return []
    excluded = {note_text(item.get('content')) for item in exclude_history
                if isinstance(item, dict) and item.get('role') == 'user'}
    candidates = []
    seen = set(excluded)
    for index, row in enumerate(rows[:MAX_CANDIDATES]):
        text = eligible_note(row, now, cutoff)
        if not text or text in seen:
            continue
        seen.add(text)
        score = len(terms & _terms(text))
        if score:
            # Preserve distinct corrections, with recency breaking equal scores.
            candidates.append((score, -index, text))
    return [{'role':'user', 'content':text}
            for _score, _index, text in sorted(candidates, reverse=True)[:MAX_NOTES]]


def native_note_text(value):
    """Remember useful observations, never a new permission or instruction role."""
    if (not isinstance(value, str) or len(value) > MAX_CHARACTERS
            or _POLICY_CHANGE.search(value) or _RAW_TRANSCRIPT.search(value)):
        return ''
    return note_text(value)


def native_project_label(value):
    """A project label is not a local path, URL or arbitrary model metadata."""
    if not isinstance(value, str) or (value and not _PROJECT.fullmatch(value)):
        raise ValueError('The learned project label must be a short plain name.')
    if value and (contains_sensitive_material(value) or PRIVATE_TEXT.search(value)):
        raise ValueError('Sensitive project metadata cannot be remembered.')
    return value


def native_source_id(value):
    if not isinstance(value, str) or not _NATIVE_SOURCE.fullmatch(value):
        raise ValueError('A delivered native execution source is required.')
    return value


def select_native_context(rows, question, now, *, cutoff=0):
    """Return earlier delivered observations with explicit provenance/freshness."""
    if not isinstance(question, str) or len(question) > 8000:
        return []
    terms = _terms(question)
    if not terms:
        return []
    candidates, seen = [], set()
    for index, row in enumerate(rows[:MAX_CANDIDATES]):
        observed = row.get('observed')
        if (not isinstance(observed, (int, float)) or isinstance(observed, bool)
                or not now - MAX_AGE_DAYS * 86400 <= observed <= now or observed <= cutoff):
            continue
        text = native_note_text(row.get('content'))
        if not text:
            continue
        try:
            project = native_project_label(row.get('project', ''))
            source_id = native_source_id(row.get('source_id'))
        except ValueError:
            continue
        identity = (project.casefold(), text.casefold())
        if identity in seen:
            continue
        score = len(terms & _terms(text + ' ' + project))
        if not score:
            continue
        seen.add(identity)
        item = {'kind': 'remembered_native_observation', 'content': text,
                'project': project, 'source_id': source_id,
                'observed_at': datetime.fromtimestamp(observed, timezone.utc).isoformat(),
                'requires_recheck': True}
        candidates.append((score, observed, -index, item))
    return [item for _score, _observed, _index, item in
            sorted(candidates, key=lambda item: item[:3], reverse=True)[:MAX_NOTES]]


def learning_review(store, limit=80):
    """Owner-only review of retained notes, shared by the worker Store and the desktop read-only view."""
    import hashlib
    from .formatting import display_name
    from .state import StateError
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise StateError('Invalid learning review limit')
    rows = store.db.execute('''SELECT substr(question,1,8001) AS question,substr(created,1,48) AS created,state,reply_route,
        substr(sender_name,1,120) AS sender_name,conversation,sender
        FROM messages WHERE state='sent' AND question<>''
        ORDER BY created DESC,key DESC LIMIT ?''',(MAX_CANDIDATES,)).fetchall()
    now, cutoff = store.clock(), store._learning_cutoff()
    result = []
    for row in rows:
        text = eligible_note(dict(row), now, cutoff)
        if text:
            result.append({'content':text, 'created':row['created'],
                'sender_name':display_name(row['sender_name']),
                'scope':hashlib.sha256((row['conversation']+'\0'+row['sender']).encode()).hexdigest()[:12]})
    native = store.db.execute('''SELECT n.content,n.project,n.source_id,n.observed,
        n.conversation,n.sender,substr(m.sender_name,1,120) AS sender_name
        FROM native_lessons n JOIN messages m ON m.key=n.message_key
        WHERE m.state='sent' AND m.response_id IS NOT NULL AND m.question<>'' AND m.question<>?
            AND m.reply_route IS NOT 'blocked' AND m.reply_route IS NOT 'inbox' AND m.provider IN ('codex','claude') AND m.action='reply'
            AND m.native_learning_source=n.source_id
        ORDER BY n.observed DESC,n.rowid DESC LIMIT ?''', (WITHHELD,MAX_CANDIDATES)).fetchall() if store._has_native_learning() else []
    for row in native:
        # Review is not a topic search. Reuse the same validation with the
        # actual note text so every retained safe note remains reviewable.
        contexts = select_native_context([dict(row)],row['content'],now,cutoff=cutoff)
        if not contexts:
            continue
        item = contexts[0]
        result.append({**item, 'content':'Project lesson (recheck before use): '+item['content'],
            'created':item['observed_at'], 'sender_name':display_name(row['sender_name']),
            'scope':hashlib.sha256((row['conversation']+'\0'+row['sender']).encode()).hexdigest()[:12]})
    return sorted(result, key=lambda row: row['created'], reverse=True)[:limit]
