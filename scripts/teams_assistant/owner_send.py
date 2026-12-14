"""Send on the owner's yes (Jarvis design rev 2 section 2; ATTACK-1 H2, H3, M1, M5, L4, L5; ATTACK-2 N4-N6).

From his private chat the owner asks "reply to <name> that ...". The classifier names the person (send_to); the code
picks one person from 1:1 chats in the store, a tool-free draft is written on lane Q, and a preview naming the person
and their email goes to his private chat. Only his own "yes", typed in Teams from one of his accounts in that chat and
newer than the preview message, sends exactly the previewed text, once, into the existing 1:1 chat. Both facts come from
Graph, never the store: the yes time is the Teams message's own createdDateTime (_source_created), and the preview message
Graph returns must be the signed-in account's and show exactly preview_text() of the draft being sent.

Must stay impossible: a send caused by a coworker, a voice row or any store write; a send without his Teams yes; text
other than the sent preview showed; group chats, channels, new chats; a second send of one draft; a secret value.
"""
from datetime import datetime, timezone
import json

from .delivery import ALREADY_ANSWERED
from .formatting import canonical_reply, display_name, text_body, timestamp, utc
from .graph import ApiError
from .lessons import hidden_characters
from .privacy import contains_sensitive_material, refresh_known_secrets
from . import engine_rows, owner_inbox, voice_intake

DRAFT_KEY = 'owner_send_draft'
DRAFT_SECONDS = 15 * 60
TARGET_DAYS = 30
MAX_CANDIDATE_CHATS = 5
YES = frozenset(('yes', 'send', 'send it'))
DRAFT_LINE = 'Write only the message to send to {name}, in the owner\'s voice, from the work sources.'
NOTHING_WAITING = 'Nothing is waiting to send.'
DRAFT_HELD = 'Draft held: it contained hidden characters or a credential value; nothing sent'
DRAFT_WAITING = 'Draft held: another draft is waiting for an answer; nothing sent'
STATES = ('open', 'cancelled', 'sent', 'expired')


def preview_text(name, email, text):
    """The one preview wording: draft(), the stored preview row and the Teams read-back all compare to it whole."""
    return f"To {name} <{email}>:\n\n{text}\n\nReply yes in Teams to send; anything else cancels."


def is_yes(question):
    """L5: the stored question, stripped and casefolded with trailing . and ! removed, is yes, send or send it."""
    return isinstance(question, str) and question.strip().casefold().rstrip('.!').strip() in YES


def load(store):
    try:
        value = json.loads(store.get_meta(DRAFT_KEY) or 'null')
    except ValueError:
        return None
    keys = {'preview_key', 'preview_conversation', 'chat_id', 'person_id', 'name', 'email', 'text', 'created', 'state',
            'followed'}
    if (not isinstance(value, dict) or set(value) != keys or value['state'] not in STATES
            or not isinstance(value['created'], (int, float)) or isinstance(value['created'], bool)
            or not isinstance(value['followed'], bool)
            or any(not isinstance(value[name], str) for name in keys - {'created', 'followed'})):
        return None
    return value


def _save(db, value):
    db.execute('INSERT INTO metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (DRAFT_KEY, json.dumps(value, sort_keys=True)))


def _set_state(store, draft, state, followed=False):
    with store.db:
        _save(store.db, {**draft, 'state': state, 'followed': followed})


def _say(assistant, row, text, provider):
    """A fixed owner-facing answer; it goes through the normal delivery checks like any reply."""
    assistant.store.update(row['key'], 'generating', reply_route='project')
    return text, provider


def pending(store, draft, now):
    """H3: open, under 15 minutes old, and its preview row is sent and is exactly this draft's preview."""
    if draft is None or draft['state'] != 'open' or not 0 <= now - draft['created'] < DRAFT_SECONDS:
        return False
    preview = store.get(draft['preview_key'])
    return bool(preview and preview['state'] == 'sent' and preview['response_id']
                and draft['text'] and preview['reply'] == preview_text(draft['name'], draft['email'], draft['text']))


def before_classify(assistant, row, provider):
    """Checked before classify: a yes answers a waiting draft; None lets the turn continue normally."""
    store, now = assistant.store, assistant.clock()
    draft = load(store)
    if draft is None or row.get('_owner_private_chat') is not True:
        return None
    recent = 0 <= now - draft['created'] < 2 * DRAFT_SECONDS
    if draft['state'] != 'open' and not draft['followed'] and row['conversation'] == draft['preview_conversation'] \
            and not voice_intake.is_voice(row):
        _set_state(store, draft, draft['state'], followed=True)   # L4: only his first message after the draft settled.
        return _say(assistant, row, NOTHING_WAITING, provider) if recent and is_yes(row['question']) else None
    if not is_yes(row['question']):
        return None
    if not recent:
        if draft['state'] == 'open':
            _set_state(store, draft, 'expired')
        return None   # A yes long after any draft answers something else.
    if draft['state'] != 'open':
        return None
    if voice_intake.is_voice(row):   # H2: a spoken yes never confirms; the draft is unchanged.
        return _say(assistant, row, voice_intake.IN_TEAMS_ONLY, provider)
    if row['conversation'] != draft['preview_conversation']:
        return None
    if not pending(store, draft, now):
        _set_state(store, draft, 'expired', followed=True)
        return _say(assistant, row, NOTHING_WAITING, provider)
    if not _answers_preview(assistant, row, draft, store.get(draft['preview_key'])['response_id']):
        return None   # Not an answer to this preview; after classify it cancels the draft like any other message.
    return _confirm(assistant, row, draft, provider)


def _shown(text):
    return ' '.join(text.split())


def _answers_preview(assistant, row, draft, preview_id):
    """N5 and H3 from Graph only (read once): the preview message is the signed-in account's own, shows exactly this
    draft's preview (whole text, whitespace aside), and the yes message's own Teams time (_source_created, never the
    stored row) is newer."""
    try:
        message = assistant.graph.get_chat_message(draft['preview_conversation'][len('chat:'):], preview_id)
        return (message.get('id') == preview_id and ((message.get('from') or {}).get('user') or {}).get('id') == assistant.user
                and _shown(text_body(message)) == _shown(preview_text(draft['name'], draft['email'], draft['text']))
                and timestamp(row.get('_source_created')) > timestamp(message['createdDateTime']))
    except (ApiError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _person_email(assistant, chat_id, person_id):
    """M5: the person's email from a fresh member read, or None."""
    for member in assistant.graph.members(chat_id):
        if isinstance(member, dict) and member.get('userId') == person_id:
            email = member.get('email')
            return email if isinstance(email, str) and email else None
    return None


def _fresh_target(assistant, chat_id, person_id):
    """A 1:1 chat whose fresh members are exactly the signed-in account and the person; their email, else None."""
    chat = assistant.graph.get_chat(chat_id)
    if not isinstance(chat, dict) or chat.get('id') != chat_id or chat.get('chatType') != 'oneOnOne':
        return None
    allowed = assistant._trusted_members(chat_id, refresh=True)
    if set(allowed) != {assistant.user, person_id} or person_id == assistant.user:
        return None
    return _person_email(assistant, chat_id, person_id)


def _confirm(assistant, row, draft, provider):
    store, now, text = assistant.store, assistant.clock(), draft['text']
    try:
        email = _fresh_target(assistant, draft['chat_id'], draft['person_id'])
    except ApiError:
        email = None
    refresh_known_secrets()
    if email != draft['email'] or contains_sensitive_material(text) or hidden_characters(text.replace('\n', ' ')):
        _set_state(store, draft, 'expired')
        return _say(assistant, row, f"Not sent to {draft['name']}: the chat or the text no longer passes its checks.", provider)
    key = 'owner-send:' + draft['preview_key']
    conversation = 'chat:' + draft['chat_id']

    def settle(db):   # N4 / M1: in the transaction that creates the send row, before the POST.
        db.execute("""UPDATE messages SET state='ignored',last_error=?,updated=? WHERE conversation=?
                      AND state IN ('queued','generating','prepared','draft') AND key<>?""",
                   (ALREADY_ANSWERED, now, conversation, key))
        _save(db, {**draft, 'state': 'sent'})
    if not engine_rows.insert(store, key, conversation, {'kind': 'chat', 'chat_id': draft['chat_id']}, assistant.user,
                              state='sending', reply=text, before=settle):
        return _say(assistant, row, NOTHING_WAITING, provider)   # One draft, one send row, ever.
    try:
        engine_rows.post(store, assistant.graph, key, draft['chat_id'], text)
    except ApiError as error:
        if error.uncertain:
            return _say(assistant, row, f"Sending to {draft['name']}: the outcome is unknown; it is not sent again.", provider)
        reason = f'Teams refused the send ({error.status})' if error.status else 'Teams refused the send'
        store.update(key, 'rejected', next_attempt=0, last_error=reason)
        return _say(assistant, row, f"Not sent to {draft['name']}: {reason}.", provider)
    return _say(assistant, row, f"Sent to {draft['name']}.", provider)


def _candidates(assistant, send_to, now):
    """People in 1:1-capable chats of the last 30 days whose name matches: full name, else a unique first name."""
    wanted = ' '.join(send_to.casefold().split())
    owners = {assistant.user, *assistant.behavior.get('native_owner_user_ids', ())} - {None}
    rows = assistant.store.db.execute(
        '''SELECT conversation,sender,sender_name,max(created) AS last FROM messages WHERE created>=? AND question<>''
           AND conversation LIKE 'chat:%' AND sender_name<>'' GROUP BY conversation,sender ORDER BY last DESC''',
        (utc(_utc(now - TARGET_DAYS * 86400)),)).fetchall()
    people = {}
    for row in rows:
        if row['sender'] not in owners and row['sender_name']:
            people.setdefault(row['sender'], {'name': row['sender_name'], 'chats': []})['chats'].append(row['conversation'])
    full = [pid for pid, person in people.items() if ' '.join(person['name'].casefold().split()) == wanted]
    first = [pid for pid, person in people.items() if (person['name'].casefold().split() or [''])[0] == wanted]
    return [(pid, people[pid]) for pid in (full or first)]


def _utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


def after_classify(assistant, row, verdict, provider):
    """After classify: send_to honoured only on the owner's private-chat rows (L4); returns an outcome or None."""
    from .lanes import Pending
    owner = row.get('_owner_private_chat') is True
    send_to = verdict.get('send_to', '') if owner and isinstance(verdict.get('send_to'), str) else ''
    verdict['send_to'] = send_to.strip()
    store, now = assistant.store, assistant.clock()
    draft = load(store) if owner else None
    if not verdict['send_to']:
        if draft is not None and draft['state'] == 'open':
            _set_state(store, draft, 'cancelled')   # Any other owner message cancels the draft.
        return None
    if pending(store, draft, now):   # N6: never replaced; the waiting draft is answered first.
        return _say(assistant, row, f"A draft to {draft['name']} is waiting; answer it first.", provider)
    matches = _candidates(assistant, verdict['send_to'], now)
    if len(matches) != 1:
        names = ', '.join(sorted({person['name'] for _, person in matches}))
        return _say(assistant, row, (f'Several people match that name: {names}. Say the full name.' if names
                                     else 'I found nobody by that name in your 1:1 chats of the last 30 days.'), provider)
    person_id, person = matches[0]
    target = None
    for conversation in person['chats'][:MAX_CANDIDATE_CHATS]:
        chat_id = conversation[len('chat:'):]
        try:
            email = _fresh_target(assistant, chat_id, person_id)
        except ApiError:
            email = None
        if email:
            target = {'chat_id': chat_id, 'person_id': person_id, 'name': display_name(person['name']), 'email': email}
            break
    if target is None:
        return _say(assistant, row, f"I can only write to {person['name']} in your existing 1:1 chat, and none is available.",
                    provider)
    store.update(row['key'], 'generating', reply_route='project')
    return Pending(row, [], verdict, provider, {'owner_send': target})


def draft(ai, row, target, provider, tool_free):
    """Lane Q, inference only: the tool-free draft and the preview that shows it verbatim (H3)."""
    if not tool_free:
        raise owner_inbox.HeldReply(owner_inbox.QUICK_UNAVAILABLE)
    question = DRAFT_LINE.format(name=target['name']) + '\n\n' + row['question']
    result = ai.answer_without_tools(question, ())
    answer, _ = result
    reply = answer.get('reply') if isinstance(answer, dict) else None
    text = canonical_reply(reply.strip()) if isinstance(reply, str) else ''
    if not text or len(text) > 2000:
        raise ValueError('Invalid reply')
    if any(hidden_characters(value.replace('\n', ' ')) or contains_sensitive_material(value) for value in (reply, text)):
        raise owner_inbox.HeldReply(DRAFT_HELD)
    row.update(_owner_send_draft={**target, 'text': text}, _decision='general', _evidence=[], _native=False,
               _tool_free=True, _observed=())
    return (preview_text(target['name'], target['email'], text),
            getattr(result, 'provider', None) if getattr(result, 'provider', None) in ('codex', 'claude') else provider)


def record(assistant, row):
    """Main thread, before the preview is prepared: the draft record that a later Teams yes may send.

    False when another draft is still open (two owner aliases drafting at once): this preview is held, never sent.
    """
    value = row.pop('_owner_send_draft', None)
    if value is None:
        return True
    store, now = assistant.store, assistant.clock()
    current = load(store)
    if current is not None and current['state'] == 'open' and current['preview_key'] != row['key'] \
            and 0 <= now - current['created'] < DRAFT_SECONDS:
        store.update(row['key'], 'rejected', reply=None, next_attempt=0, last_error=DRAFT_WAITING)
        return False
    with store.db:
        _save(store.db, {**value, 'preview_key': row['key'], 'preview_conversation': row['conversation'],
                         'created': now, 'state': 'open', 'followed': False})
    return True
