"""Local work-calendar intent; no files, providers or message authority."""
from datetime import date, datetime, timedelta
import re


_MONTHS = ('january february march april may june july august september '
           'october november december').split()


def has_day_reference(question):
    if not isinstance(question, str):
        return False
    months = '|'.join(dict.fromkeys(value for month in _MONTHS for value in (month, month[:3])))
    return bool(re.search(r'\b(?:today|tonight|yesterday|last night)\b|\b\d{4}-\d{2}-\d{2}\b'
                          r'|\b(?:' + months + r')\.?\s+\d{1,2}(?:st|nd|rd|th)?\b', question[:12000], re.I))


def validate_day(value, now):
    today = now.date() if isinstance(now, datetime) else now
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Work-history day must be an ISO calendar date.')
    result = date.fromisoformat(value)
    if result > today or result.year < 2000:
        raise ValueError('Work-history day is outside the available past calendar.')
    return result.isoformat()


def _mentioned_days(question, now):
    today = now.date() if isinstance(now, datetime) else now
    text = question[:12000].lower()
    found = re.findall(r'\b\d{4}-\d{2}-\d{2}\b', text)
    if re.search(r'\byesterday\b|\blast night\b', text):
        found.append((today - timedelta(days=1)).isoformat())
    if re.search(r'\btoday\b|\btonight\b', text):
        found.append(today.isoformat())
    for index, month in enumerate(_MONTHS, 1):
        for match in re.finditer(r'\b(?:' + month + '|' + month[:3] + r')\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b', text):
            found.append(date(int(match[2] or today.year), index, int(match[1])).isoformat())
    return list(dict.fromkeys(validate_day(value, now) for value in found))


def resolve_day(question, now, *, history=(), explicit=None):
    """Resolve one requested day; None means unpinned current/multi-day context.

    Only user turns can supply a follow-up date. Earlier assistant explanations
    of missing access are not operational evidence or calendar authority.
    """
    if explicit is not None:
        return validate_day(explicit, now)
    if not isinstance(question, str):
        raise ValueError('Work-history intent must be text.')
    mentioned = _mentioned_days(question, now)
    if mentioned:
        return mentioned[0] if len(mentioned) == 1 else None
    if re.search(r'\b(?:now|current(?:ly)?|right now|latest)\b', question, re.I):
        return None
    if re.search(r'\b(?:history|records?|sessions?|access|evidence|that update)\b', question, re.I):
        for item in reversed(list(history)[-20:]):
            if isinstance(item, dict) and item.get('role') == 'user' and isinstance(item.get('content'), str):
                days = _mentioned_days(item['content'], now)
                if days:
                    return days[0] if len(days) == 1 else None
                if re.search(r'\b(?:now|current(?:ly)?|right now|latest)\b', item['content'], re.I):
                    return None
    return None
