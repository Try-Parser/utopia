"""Bounded, provenance-preserving activity context selection."""
import re


def _value(source, key, default=''):
    return source.get(key, default) if isinstance(source, dict) else getattr(source, key, default)


def is_work_report(source):
    return (_value(source, 'origin') == 'activity'
            and not _value(source, 'id').startswith('activity-unavailable-')
            and bool(re.search(r': (?:visible work update|reported work) ', _value(source, 'title'))))


def linked_issue_keys(activity, projects, limit=3):
    allowed = {value.upper() for value in projects if isinstance(value, str)}
    keys = []
    for source in list(activity)[:16]:
        if not is_work_report(source):
            continue
        for project, number in re.findall(r'\b([A-Z][A-Z0-9_]{1,20})-([1-9][0-9]{0,10})\b',
                                         _value(source, 'text')[:16000], re.I):
            key = project.upper() + '-' + number
            if project.upper() in allowed and key not in keys:
                keys.append(key)
                if len(keys) >= limit:
                    return keys
    return keys


def select_activity_context(activity, connected, limit=12):
    """Keep both leading interleaved work reports and reserve linked-ticket room."""
    activity, connected = list(activity)[:16], list(connected)[:16]
    reports = [source for source in activity if is_work_report(source)]
    ordered = reports[:2] + connected[:3] + reports[2:] + [source for source in activity if not is_work_report(source)]
    chosen, seen = [], set()
    for source in ordered:
        identity = _value(source, 'id')
        if identity not in seen:
            chosen.append(source)
            seen.add(identity)
        if len(chosen) >= limit:
            break
    return chosen
