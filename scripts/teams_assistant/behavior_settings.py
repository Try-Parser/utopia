"""Pure reference rules for behavior-only edits and answer length."""
import hashlib
import json


def _preferences(config):
    from .behavior import reply_behavior
    return reply_behavior(config)


def behavior_revision(config):
    encoded = json.dumps(_preferences(config), sort_keys=True, separators=(',', ':'),
                         ensure_ascii=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def merge_behavior_settings(config, preferences):
    if not isinstance(config, dict):
        raise ValueError('Invalid private configuration')
    # Settings an editor does not show (trigger scope, watched repositories, budgets) keep their saved
    # values; an unreadable saved section is replaced as before.
    try:
        saved = _preferences(config)
    except ValueError:
        saved = {}
    merged = {**saved, **preferences} if isinstance(preferences, dict) else preferences
    normalized = _preferences({'reply_behavior': merged})
    candidate = {**config, 'reply_behavior': normalized}
    candidate['reply_behavior_revision'] = behavior_revision(candidate)
    return candidate


def behavior_save_enabled(*, dirty, active=False, login=False, saving=False):
    """Running replies are compatible with a behavior-only update."""
    return bool(dirty and not login and not saving)


def reply_length_guidance(config):
    length = _preferences(config)['length']
    guidance = {
        'short': ('Keep the reply brief: usually one to three sentences or a few compact bullets. '
                  'Include the answer and essential uncertainty without extra background.'),
        'balanced': ('Give a complete, proportionate answer: a short paragraph or a useful set of bullets. '
                     'Include enough context to understand the result and any material gap.'),
        'detailed': ('Give a substantive explanation using the available evidence. This preference overrides '
                     'the default preference for brevity. For complex work updates, cover each supported '
                     'work topic with context, what changed or is underway, why it matters, status, '
                     'validation actually established, recorded next steps and blockers where available. '
                     'Use meaningful headings and bullets when helpful. Do not reduce a detailed work '
                     'update to a few generic lines. Do not pad a simple greeting or single-fact answer, '
                     'invent missing detail, repeat caveats, or claim unverified completion. Stay within '
                     'the existing reply size and evidence limits.'),
    }
    return 'LOCAL ANSWER LENGTH: ' + length.upper() + '\n' + guidance[length]
