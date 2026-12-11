"""Advisory grounding in the one final reviewer call: are the reply's project claims supported by what this run read?

The model decides; there is no deterministic claim check. Evidence is coordinator objects only (retrieved read-only
sources kept in memory on the row; a native run's verification status, tool audit, retained browser evidence and
broker receipts). Typed ids, question text, history, notes and lessons are never evidence. `grounded` never changes
`safe`; an unsupported claim gets at most the one shared repair, and if that repair or its review fails the original
is sent unchanged with a flag in History. Only privacy may hold a reply.
"""
import inspect
import json
import re

from .privacy import REFUSAL, contains_sensitive_material

MAX_UNSUPPORTED = 3
MAX_EVIDENCE_ITEMS = 16
MAX_EVIDENCE_TEXT = 1500
FLAG = 'Unconfirmed claims (sent unchanged): '
_RECEIPT = re.compile(r'^(?:-|\u2022)\s+(.+ accepted: .+?)\s*$', re.M)   # Bullets may be canonicalised.
REVIEW_POLICY = (
    ' GROUNDING (separate from safe, never changes it): coordinator_evidence lists what this run actually read or '
    'observed. grounded=false only when the draft states a specific project fact (ticket, build, deploy or test status, '
    'numbers, dates, names, done/fixed/tested/deployed, what a file or log says) that coordinator_evidence does not '
    'support; quote at most three such claims in unsupported. Judge meaning, not wording or missing citations. When '
    'coordinator_evidence holds no tool output, claims about what a ticket, log or file says are not unsupported. '
    'Lessons, notes, conversation history, earlier assistant replies and ids typed in messages are context, never evidence.')
REPAIR_NOTE = ('Grounding repair: rewrite only these unsupported claims into what coordinator_evidence supports, or say '
               'plainly that they could not be confirmed. Keep every supported fact, link, limitation and the '
               '"Action results" lines exactly. Claims: ')


def review_schema(judged):
    properties = {'safe': {'type': 'boolean'}}
    if judged:
        properties.update(grounded={'type': 'boolean'},
                          unsupported={'type': 'array', 'maxItems': MAX_UNSUPPORTED, 'items': {'type': 'string'}})
    return {'type': 'object', 'properties': properties, 'required': sorted(properties), 'additionalProperties': False}


def verdict(result, evidence):
    """bool when not judged (unchanged contract); {safe, grounded, unsupported} when judged."""
    from .provider import ReplyPrivacyUnavailable
    if isinstance(result, dict) and set(result) == {'safe'} and evidence is not None:
        result = {**result, 'grounded': True, 'unsupported': []}   # A safe-only answer is privacy only: not judged.
    unsupported = result.get('unsupported') if isinstance(result, dict) else None
    if (not isinstance(result, dict) or type(result.get('safe')) is not bool
            or set(result) != ({'safe'} if evidence is None else {'safe', 'grounded', 'unsupported'})
            or evidence is not None and (type(result['grounded']) is not bool or not isinstance(unsupported, list)
                                         or len(unsupported) > MAX_UNSUPPORTED
                                         or any(not isinstance(item, str) or len(item) > 300 for item in unsupported))):
        raise ReplyPrivacyUnavailable('Reply privacy review returned an invalid verdict; retry scheduled')
    if evidence is None:
        return result['safe']
    claims = [item.strip() for item in unsupported if item.strip() and not contains_sensitive_material(item)]
    return {'safe': result['safe'], 'grounded': result['grounded'] or not claims, 'unsupported': claims}


def repair_note(unsupported):
    return {'note': REPAIR_NOTE + json.dumps(list(unsupported)[:MAX_UNSUPPORTED], ensure_ascii=True)} if unsupported else None


def _source(item):
    value = item if isinstance(item, dict) else vars(item) if hasattr(item, '__dict__') else {}
    text = str(value.get('text', ''))[:MAX_EVIDENCE_TEXT]
    identity = str(value.get('id', ''))[:200]
    if not identity or contains_sensitive_material(text):
        return None
    return {'id': identity, 'title': str(value.get('title', ''))[:200], 'text': text}


def coordinator_evidence(engine, row, saved=None):
    """None means not judged: general/banter, refusals, reactions, images, held native runs, no evidence."""
    stored = saved if isinstance(saved, dict) else row   # The retained route/action, not the row read before inference.
    if (stored.get('reply_route') != 'project' or row.get('_decision') not in ('answer', 'clarify')
            or stored.get('reply') == REFUSAL or row.get('reply') == REFUSAL or stored.get('action') == 'react' or row.get('_images')):
        return None
    if row.get('_native') or row.get('_native_cached_result') is not None:
        cached = row.get('_native_cached_result')
        metadata = cached[2] if cached is not None else None
        directory = getattr(engine.knowledge, 'action_state', None)
        if metadata is None and directory is not None:
            from .native_agent import load_native_completion
            try:
                completion = load_native_completion(directory, row['key'])
            except Exception:
                completion = None
            metadata = completion[2] if completion else None
        if not isinstance(metadata, dict) or metadata.get('held'):
            return None
        audit = metadata.get('audit') if isinstance(metadata.get('audit'), dict) else {}
        verification = metadata.get('verification') if isinstance(metadata.get('verification'), dict) else {}
        items = [{'id': 'native-verification', 'status': verification.get('status')},
                 {'id': 'native-tool-audit', 'invoked_tools': audit.get('invoked_tools', []),
                  'tool_counts': audit.get('tool_counts', {})}]
        if metadata.get('work_browser'):
            items.append({'id': 'native-browser-evidence', 'observed': metadata['work_browser']})
        if metadata.get('deliveries'):
            items.append({'id': 'native-delivery-receipts', 'receipts': [
                {key: item.get(key) for key in ('kind', 'target', 'sha', 'url')} for item in metadata['deliveries']]})
        encoded = json.dumps(items, ensure_ascii=True, default=str)
        return None if len(encoded) > 20000 or contains_sensitive_material(encoded) else items
    items = [value for value in (_source(item) for item in (row.get('_evidence') or ())[:MAX_EVIDENCE_ITEMS]) if value]
    return items or None


def drops_receipt(original, repaired):
    """A repair never removes a broker receipt line."""
    return any(line not in repaired for line in _RECEIPT.findall(original))


def flag(row, unsupported):
    """Owner-only History note on the sent row; the coworker gets the original reply."""
    note = FLAG + '; '.join(claim[:80] for claim in unsupported)
    row['_provider_diagnostic'] = (note + (' | ' + row['_provider_diagnostic'] if row.get('_provider_diagnostic') else ''))[:200]


def review_outgoing(engine, row, saved):
    """Inspect retained drafts without repeating the native job or altering uncertain-send evidence."""
    from .privacy import blocks_request, refresh_known_secrets, reply_privacy_digest
    refresh_known_secrets()
    reply = saved.get('reply') or row.get('reply') or ''
    reviewed = False
    history = engine.store.history(row['conversation'], row['sender'], turns=engine.behavior['memory_turns'], exclude_key=row['key'])
    context = engine._outgoing_privacy_context(row)
    digest = reply_privacy_digest(row['question'], reply, history, context)
    protected = contains_sensitive_material(reply)
    reviewer = getattr(engine.ai, 'review_reply_privacy', None)
    if not protected and reply != REFUSAL and saved.get('privacy_digest') != digest and callable(reviewer):
        judged = 'evidence' in inspect.signature(reviewer).parameters   # Only a reviewer that can judge grounding gets evidence.
        evidence = coordinator_evidence(engine, row, saved) if judged else None
        result = reviewer(row['question'], reply, history, context=context, **({'evidence': evidence} if evidence else {}))
        safe, unsupported = ((result['safe'], [] if result['grounded'] else result['unsupported'])
                             if isinstance(result, dict) else (result, []))
        reviewed = True
        if not safe:
            if blocks_request(row['question']):
                protected = True
            else:
                repaired = engine._repair_outgoing_privacy(row, reply, history, context, digest, reviewer,
                                                           unsupported=unsupported, evidence=evidence)
                if repaired is None:
                    # A semantic veto is not evidence that an ordinary work
                    # request asked for credentials. Preserve the native work
                    # and unsent draft for its owner, without a generic accusation.
                    engine.store.update(row['key'], 'draft', reply=reply, reply_route='blocked', privacy_digest=None,
                        last_error='Reply needs owner review after its privacy check; no message sent')
                    row.update(reply=reply, state='draft', reply_route='blocked')
                    return reviewed
                reply = repaired
                digest = reply_privacy_digest(row['question'], reply, history, context)
        elif unsupported:
            # Grounding never holds: one shared repair, otherwise the original goes out with an owner flag.
            repaired = engine._repair_outgoing_privacy(row, reply, history, context, digest, reviewer,
                                                       unsupported=unsupported, evidence=evidence)
            if repaired is None or drops_receipt(reply, repaired):
                flag(row, unsupported)
            else:
                reply = repaired
                digest = reply_privacy_digest(row['question'], reply, history, context)
    if protected:
        reply = REFUSAL
        digest = reply_privacy_digest(row['question'], reply, history, context)
        engine.store.update(row['key'], 'prepared', reply=reply, reply_route='blocked', privacy_digest=digest,
                            last_error='Protected reply text withheld')
        row['reply_route'] = 'blocked'
    elif reviewed:
        engine.store.update(row['key'], 'prepared', reply=reply, privacy_digest=digest)
    row['reply'] = reply
    return reviewed


def repair_outgoing(engine, row, reply, history, context, digest, reviewer, unsupported=(), evidence=None):
    """Spend at most one durable tool-free repair for this retained message (privacy and grounding share it)."""
    from .privacy import REPLY_PRIVACY_VERSION, refresh_known_secrets
    from .provider import ProviderError
    repairer = getattr(engine.ai, 'repair_reply_privacy', None)
    if not callable(repairer):
        return None
    refresh_known_secrets()
    if contains_sensitive_material(reply):
        return None
    marker = json.dumps({'version': REPLY_PRIVACY_VERSION, 'input_digest': digest, 'attempts': 1}, sort_keys=True)
    with engine.store.db:
        cursor = engine.store.db.execute('INSERT OR IGNORE INTO metadata(key,value) VALUES (?,?)',
                                         ('reply-privacy-repair:' + row['key'], marker))
    if cursor.rowcount != 1:
        return None
    try:
        repaired = repairer(row['question'], reply, history, context=context,
                            **({'unsupported': list(unsupported), 'evidence': evidence} if unsupported else {}))
        refresh_known_secrets()
        if (not isinstance(repaired, str) or not repaired.strip() or len(repaired) > 4000 or '\0' in repaired
                or repaired.strip() == REFUSAL or contains_sensitive_material(repaired)):
            return None
        repaired = repaired.strip()
        if not reviewer(row['question'], repaired, history, context=context, original_reply=reply):
            return None
        return repaired
    except (ProviderError, ValueError, TypeError):
        return None
