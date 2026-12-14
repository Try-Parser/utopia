"""Worker side of voice (Jarvis design rev 2 section 3, ATTACK-1 M4 and H2): a spoken request becomes an owner turn.

Contract with the desktop (voice.py, the Hold-to-talk button):
- The desktop WRITES metadata key `voice-request:<uuid4>` with JSON {"text": str, "at": ISO-8601 time} into the
  worker's delivery.sqlite3, and nothing else.
- The worker main thread ingests it (ingest_requests) with store.ingest_event into the remembered owner chat as a
  turn of the owner's alias (record id `voice:<uuid>`), then deletes the key. The answer is posted to Teams as
  "You asked (voice): <question>" followed by the answer.
- The desktop READS read_voice_reply(db, uuid) (its voice.READ_VOICE_REPLY seam): the answer text to speak, '' when
  the request ended without one, None while it is still waiting. voice_reply gives the same with its state.

A voice turn is an owner turn only while fresh Graph facts say the chat is still his private chat (turn_inputs). It never
confirms an outward send: any local process running as the owner can write the metadata (named residual), so only his
own "yes" typed in Teams sends (owner_send.py). A spoken yes gets IN_TEAMS_ONLY.
"""
from datetime import datetime, timezone
import json
import re

from .formatting import timestamp, utc
from .lessons import hidden_characters
from .privacy import WITHHELD, blocks_request
from . import owner_inbox

REQUEST_PREFIX = 'voice-request:'
SOURCE_PREFIX = 'voice:'
POSTED_LEAD = 'You asked (voice): '
IN_TEAMS_ONLY = 'Say yes in Teams to send it.'
MAX_TEXT = 2000
MAX_PER_PASS = 5
MAX_AGE_SECONDS = 600   # A request the worker did not reach within ten minutes is dropped, never answered late.
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')
NOT_PRIVATE = 'Voice request: conversation is no longer the owner private chat'
HELD = 'Voice answer held: it contained hidden characters; nothing sent'


def is_voice(row):
    source = row.get('source_id') if isinstance(row, dict) else None
    return isinstance(source, str) and source.startswith(SOURCE_PREFIX)


def _spoken_text(value):
    """The stripped spoken text, or None when it is not plain readable text the owner could have said."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_TEXT or hidden_characters(text.replace('\n', ' ')):
        return None
    return text


def _record(key, raw, chat, now):
    request = key[len(REQUEST_PREFIX):]
    if not _UUID.fullmatch(request):
        return None
    try:
        value = json.loads(raw)
        when = timestamp(value['at']).timestamp()
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if not isinstance(value, dict) or set(value) != {'text', 'at'} or not now - MAX_AGE_SECONDS <= when <= now + 60:
        return None
    text = _spoken_text(value['text'])
    if text is None:
        return None
    return {'id': SOURCE_PREFIX + request, 'sender': chat['alias'], 'sender_name': chat['name'],
            'question': WITHHELD if blocks_request(text) else text, 'created': utc(_utc(now)),
            'destination': {'kind': 'chat', 'chat_id': chat['chat_id']}, 'source_revision': 'voice',
            'parent_key': None, 'parent_known': True}   # No reply parent by design (as execution_recovery's).


def _utc(now):
    return datetime.fromtimestamp(now, timezone.utc)


def ingest_requests(assistant):
    """Main thread, every worker pass: queue waiting voice requests as owner turns; returns how many were queued."""
    store = assistant.store
    rows = store.db.execute("SELECT key,value FROM metadata WHERE key LIKE 'voice-request:%' ORDER BY key LIMIT ?",
                            (MAX_PER_PASS,)).fetchall()
    if not rows:
        return 0
    chat, now, queued = owner_inbox.owner_chat(store), assistant.clock(), 0
    for key, raw in rows:
        record = _record(key, raw, chat, now) if chat is not None else None
        if record is not None:
            store.ingest_event('chat:' + chat['chat_id'], [record])   # request_scopes like any message (M4).
            queued += 1
        with store.db:
            store.db.execute('DELETE FROM metadata WHERE key=?', (key,))
    return queued


def turn_inputs(assistant, row, destination):
    """Replaces Assistant._turn_inputs for voice rows: fresh chat and members, no context, images, files or parent."""
    if not is_voice(row):
        return assistant._turn_inputs(row, destination)
    row['_owner_private_chat'] = False
    chat = assistant.graph.get_chat(destination['chat_id']) if destination.get('kind') == 'chat' else None
    allowed = assistant._trusted_members(destination['chat_id'], refresh=True) if isinstance(chat, dict) else ()
    if not (isinstance(chat, dict) and chat.get('id') == destination['chat_id'] and owner_inbox.owner_private_chat(
            chat, allowed, row['sender'], assistant.user, assistant.behavior.get('native_owner_user_ids', ()))):
        assistant.store.update(row['key'], 'rejected', last_error=NOT_PRIVATE)
        return (), ()
    row['_owner_private_chat'] = True
    row['_explicit_mention'] = True   # Always a written answer, never a reaction to a message Teams does not hold.
    row['_attached_file_text'] = []
    return (), ()


def posted_text(row):
    """The exact text posted for a row: a voice turn names its spoken question first; any other row posts its reply."""
    reply = row.get('reply')
    if not is_voice(row) or not isinstance(reply, str):
        return reply
    lead = POSTED_LEAD + row['question'] + '\n\n'
    return reply if reply.startswith(lead) else lead + reply


def voice_reply(db, request_id):
    """For the desktop: {'state': 'waiting'|'answering'|'sent'|'not_sent'|'unknown', 'text': answer or None}.

    db is any sqlite3 connection to the worker's delivery.sqlite3 (the desktop opens it read-only). text is the
    answer without the "You asked (voice)" lead, given only once the Teams message is sent.
    """
    if not isinstance(request_id, str) or not _UUID.fullmatch(request_id):
        return {'state': 'unknown', 'text': None}
    if db.execute('SELECT 1 FROM metadata WHERE key=?', (REQUEST_PREFIX + request_id,)).fetchone():
        return {'state': 'waiting', 'text': None}
    row = db.execute('SELECT state,question,reply FROM messages WHERE source_id=? ORDER BY created DESC LIMIT 1',
                     (SOURCE_PREFIX + request_id,)).fetchone()
    if row is None:
        return {'state': 'unknown', 'text': None}
    state, question, reply = row[0], row[1], row[2]
    if state == 'sent' and isinstance(reply, str):
        lead = POSTED_LEAD + (question or '') + '\n\n'
        return {'state': 'sent', 'text': reply[len(lead):] if reply.startswith(lead) else reply}
    if state in ('rejected', 'ignored', 'draft'):
        return {'state': 'not_sent', 'text': None}
    return {'state': 'answering', 'text': None}


def read_voice_reply(db, request_id):
    """The desktop seam voice.READ_VOICE_REPLY: answer text, '' when the request ended without one, None while waiting.

    A request the worker dropped (no owner chat, too old, malformed) has neither its metadata key nor a row: ended.
    """
    result = voice_reply(db, request_id)
    if result['state'] in ('waiting', 'answering'):
        return None
    return result['text'] if result['state'] == 'sent' else ''
