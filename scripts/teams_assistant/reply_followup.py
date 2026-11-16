"""Trusted addressing predicate for positively correlated bot follow-ups.

Only the coordinator constructs these facts from current membership, sent
receipts and authenticated Graph messages. Conversation/model text is not fact.
"""
import json

SUPPORTED_REFERENCES = frozenset(('chat_replyToId', 'messageReference'))
KINDS = frozenset(('oneOnOne', 'group', 'meeting', 'channel'))
BOOLEAN_FACTS = (
    'scope_enabled', 'source_valid', 'sender_enabled', 'sender_current_member',
    'owner_current_member', 'owner_mention', 'reference_unambiguous',
    'same_destination', 'parent_fresh_accessible', 'parent_owner_authored',
    'parent_normal_nondeleted', 'parent_precedes_source',
)
MAX_ATTACHMENTS = 20
MAX_REFERENCE_BYTES = 16384


def message_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 500 and value not in ('.', '..')
            and not any(character.isspace() or ord(character) < 32 or character in '/\\?#' for character in value))


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Ambiguous message reference.')
        result[key] = value
    return result


def _constant(value):
    raise ValueError('Invalid message reference JSON.')


def _bounded(value, depth=0):
    if depth > 8:
        raise ValueError('Message reference nesting exceeded its bound.')
    if isinstance(value, dict):
        for item in value.values():
            _bounded(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _bounded(item, depth + 1)


def direct_reference(message, kind):
    """A structural hint only; receipt, destination and fresh parent proof are separate."""
    absent = {'id': None, 'reference': 'none', 'unambiguous': True}
    invalid = {'id': None, 'reference': 'none', 'unambiguous': False}
    if not isinstance(message, dict) or kind not in KINDS:
        return invalid
    body = message.get('body', {})
    attachments = message.get('attachments', [])
    if (not isinstance(body, dict) or not isinstance(body.get('content', ''), str)
            or len(body.get('content', '')) > 32768 or not isinstance(attachments, list)
            or len(attachments) > MAX_ATTACHMENTS):
        return invalid
    candidates = []
    # In channels replyToId identifies the root, not the sibling being addressed.
    if kind != 'channel' and message.get('replyToId') is not None:
        if not message_id(message['replyToId']):
            return invalid
        candidates.append(('chat_replyToId', message['replyToId']))
    for attachment in attachments:
        if not isinstance(attachment, dict):
            return invalid
        content_type = attachment.get('contentType')
        if isinstance(content_type, str) and content_type.casefold() == 'forwardedmessagereference':
            return invalid
        if content_type != 'messageReference':
            continue
        raw = attachment.get('content')
        if not isinstance(raw, str) or len(raw) > MAX_REFERENCE_BYTES:
            return invalid
        try:
            if len(raw.encode('utf-8')) > MAX_REFERENCE_BYTES:
                return invalid
            content = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)
            _bounded(content)
        except (ValueError, UnicodeError, RecursionError):
            return invalid
        if not isinstance(content, dict) or not message_id(content.get('messageId')):
            return invalid
        candidates.append(('messageReference', content['messageId']))
    if not candidates:
        return absent
    if len({identity for _, identity in candidates}) != 1:
        return invalid
    return {'id': candidates[0][1], 'reference': candidates[-1][0], 'unambiguous': True}


def routing_decision(facts):
    denied = {'route': 'denied', 'written_reply': False}
    expected = {'kind', 'reference', 'correlation', *BOOLEAN_FACTS}
    if (not isinstance(facts, dict) or set(facts) != expected
            or not all(isinstance(facts[key],str) for key in ('kind','reference','correlation'))
            or facts['kind'] not in KINDS
            or not all(type(facts[key]) is bool for key in BOOLEAN_FACTS)
            or not all(facts[key] for key in (
                'scope_enabled', 'source_valid', 'sender_enabled',
                'sender_current_member', 'owner_current_member'))):
        return denied
    if facts['owner_mention']:
        return {'route': 'mention', 'written_reply': True}
    if (facts['reference'] in SUPPORTED_REFERENCES
            and facts['correlation'] in ('sent_final_reply', 'sent_progress')
            and all(facts[key] for key in (
                'reference_unambiguous', 'same_destination', 'parent_fresh_accessible',
                'parent_owner_authored', 'parent_normal_nondeleted', 'parent_precedes_source'))):
        return {'route': 'bot_reply', 'written_reply': True}
    if facts['kind'] == 'oneOnOne':
        return {'route': 'ordinary', 'written_reply': False}
    return denied
