"""Rows the engine makes itself (Jarvis design rev 2 section 4, ATTACK-2 N1-N3): briefings, voice turns, owner sends.

An engine-made row is recognised by its source_id prefix, never by its key (store.ingest_event hashes the key from the
conversation and the record id). Graph message ids never carry these prefixes: intake refuses them. Briefing and
owner-send rows are inserted here with source_id = key; voice rows are ingested from the desktop's request.

Delivery of these rows: the exact posted text is stored as `reply` before the POST, so reconcile can match it. After a
restart (`sending` -> `uncertain`) an engine-made row with no exact match stays `uncertain` until sending_at + 600 s,
then becomes `rejected` with UNKNOWN_OUTCOME, its reply kept. Never resent, so a conversation is never blocked for good.
A self message whose text equals the stored reply of an engine-made row of the same conversation is the bot's own, in
any state: own_ids keeps it out of context reads and out of the owner's manual-reply check. Graph text is cut at
TEXT_LIMIT characters, so a message of that length matches a reply that starts with it.
"""
from datetime import datetime, timezone
import json

from .formatting import TEXT_LIMIT, text_body, utc
from .lessons import normalized

PREFIXES = ('briefing:', 'voice:', 'owner-send:')
UNKNOWN_OUTCOME = 'Outcome unknown; not resent'
RECONCILE_WINDOW = 600     # Seconds after sending_at during which an unmatched engine-made row keeps reconciling.
MAX_OWN_ROWS = 200         # Newest engine-made replies of one conversation compared against self messages.


def utc_now(now):
    return utc(datetime.fromtimestamp(now, timezone.utc))


def engine_made(row):
    """True for a row the engine made itself (briefing, voice turn, owner send)."""
    source = row.get('source_id') if isinstance(row, dict) else None
    return isinstance(source, str) and source.startswith(PREFIXES)


def unknown_after_window(row, now):
    """An engine-made row whose POST outcome stayed unknown past its reconcile window (N1)."""
    sent = row.get('sending_at')
    return engine_made(row) and isinstance(sent, (int, float)) and now >= sent + RECONCILE_WINDOW


def insert(store, key, conversation, destination, sender, *, state, last_error=None, reply=None, before=None):
    """INSERT OR IGNORE one engine-made row (source_id = key, question ''); True when this call created it.

    `before(db)` runs in the same transaction, after the insert and only when the row is new (N4: the coworker
    chat's waiting rows are settled in the transaction that creates the owner-send row).
    """
    if not key.startswith(PREFIXES) or state not in ('rejected', 'sending'):
        raise ValueError('Invalid engine-made row')
    now = store.clock()
    with store.db:
        created = store.db.execute(
            '''INSERT OR IGNORE INTO messages (key,conversation,source_id,destination,sender,question,created,state,
               reply,last_error,sending_at,updated,sender_name,reply_route) VALUES (?,?,?,?,?,'',?,?,?,?,?,?,'',?)''',
            (key, conversation, key, json.dumps(destination, sort_keys=True), sender, utc_now(now), state, reply,
             last_error, now if state == 'sending' else None, now, 'inbox' if key.startswith('briefing:') else 'project')
        ).rowcount == 1
        if created:
            store.db.execute('INSERT OR IGNORE INTO request_contexts VALUES (?,NULL,0)', (key,))
            if before is not None:
                before(store.db)
    return created


def post(store, graph, key, chat_id, text):
    """`sending` with the exact text, one send_chat, then `sent` + response_id. ApiError propagates to the caller.

    An uncertain transport outcome leaves the row `uncertain` for reconcile (N1); a certain failure leaves it to the
    caller, which rejects it with its own reason.
    """
    from .graph import ApiError
    store.update(key, 'sending', reply=text, sending_at=store.clock())
    try:
        result = graph.send_chat(chat_id, text)
        if not isinstance(result, dict) or not isinstance(result.get('id'), str):
            raise ApiError('No durable message identifier returned', uncertain=True)
    except ApiError as error:
        if error.uncertain:
            store.update(key, 'uncertain', next_attempt=store.clock() + 30, last_error='Delivery outcome unknown; reconciling')
        raise
    store.update(key, 'sent', response_id=result['id'], last_error=None)
    return result['id']


def own_ids(store, conversation, messages, user):
    """Ids of self messages whose text equals the stored reply of an engine-made row of this conversation (N2)."""
    candidates = [item for item in messages if isinstance(item, dict) and isinstance(item.get('id'), str)
                  and ((item.get('from') or {}).get('user') or {}).get('id') == user]
    if not candidates:
        return set()
    replies = {normalized(value) for (value,) in store.db.execute(
        '''SELECT reply FROM messages WHERE conversation=? AND reply IS NOT NULL AND reply<>''
           AND (source_id LIKE 'briefing:%' OR source_id LIKE 'voice:%' OR source_id LIKE 'owner-send:%')
           ORDER BY updated DESC LIMIT ?''', (conversation, MAX_OWN_ROWS))}
    replies.discard('')
    owned = set()
    for item in candidates:
        body = text_body(item) or ''
        shown = normalized(body)
        if shown and (shown in replies or len(body) >= TEXT_LIMIT and any(reply.startswith(shown) for reply in replies)):
            owned.add(item['id'])
    return owned
