"""Bounded authenticated private observations of an already-held native run.

This module has no execution/delivery/recovery API. Readback never creates a key.
The identity map stays private; public summaries contain scoped opaque references
and fixed categories/counts only. Snapshot contents and model text are not stored.
"""
from contextlib import closing
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from . import action_state
from .privacy import contains_sensitive_material

VERSION = 1
MAX_OBJECTS = MAX_OBSERVATIONS = MAX_RECORDS = 64
MAX_BROWSER_FAILURES = 16
MAX_BYTES = 262144
ERROR_CODES = frozenset(('invalid_tool_arguments', 'missing_work_argument', 'unknown_workspace',
    'invalid_work_query', 'invalid_workspace_page', 'invalid_work_path', 'missing_query_terms',
    'work_source_unavailable', 'call_budget_reached'))
BROWSER_CODES = frozenset(('operation_refused', 'operation_unconfirmed', 'observation_failed',
    'navigation_readiness_deadline', 'url_denied', 'owned_target_closed', 'unknown_target_effect',
    'navigation_failed', 'cdp_deadline', 'element_changed', 'protected_control', 'element_not_visible', 'text_deadline'))
HEX = re.compile(r'[0-9a-f]{64}\Z')
WORD = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')


class DiagnosticsError(ValueError):
    """Fixed failure: diagnostic evidence is unavailable; the attempt stays held."""


def _wire(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def _commit(key, scope, label, value):
    raw = _wire([VERSION, scope, label, value]).encode('ascii')
    if len(raw) > MAX_BYTES:
        raise DiagnosticsError('Held diagnostic input exceeded its bound.')
    return hmac.new(key, b'native-held-diagnostics\0' + raw, hashlib.sha256).hexdigest()


def _number(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _identity(value):
    if not isinstance(value, str) or len(value) > 4096 or contains_sensitive_material(value):
        return None
    if any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        return None
    return value


def _metadata(key, scope, value):
    result = {'present': value is not None, 'commitment': _commit(key, scope, 'metadata', value)}
    if isinstance(value, dict):
        for field in ('size', 'mtime_ns'):
            if _number(value.get(field)):
                result[field] = value[field]
        if value.get('kind') in ('file', 'directory', 'symlink', 'other'):
            result['kind'] = value['kind']
        state = value.get('state')
        if isinstance(state, str) and re.fullmatch(r'[?!12u .MADRCU]{1,12}', state):
            result['state'] = state
        if value.get('error'):
            result['unreadable'] = True
    elif isinstance(value, (tuple, list)) and len(value) == 2 and all(_number(v) for v in value):
        result.update(size=value[0], mtime_ns=value[1])
    return result


def project_tool_errors(value):
    """Validate the trusted broker's fixed diagnostic contract, never its arguments."""
    if value is None:
        return {'available': False, 'total': None, 'truncated': False, 'errors': []}
    if (not isinstance(value, dict) or set(value) != {'version', 'total', 'truncated', 'errors'}
            or type(value['version']) is not int or value['version'] != 1 or not _number(value['total'])
            or type(value['truncated']) is not bool or not isinstance(value['errors'], list)
            or len(value['errors']) > 16 or value['total'] < len(value['errors'])
            or value['truncated'] != (value['total'] > len(value['errors']))):
        raise DiagnosticsError('Parent tool diagnostics are invalid.')
    for row in value['errors']:
        if (not isinstance(row, dict) or set(row) != {'tool', 'error_code', 'category', 'argument_fields_valid',
                'fields_present', 'workspace_id_supplied', 'workspace_recognized'}
                or not isinstance(row['tool'], str) or not WORD.fullmatch(row['tool'])
                or row['error_code'] not in ERROR_CODES or row['category'] not in ('validation', 'unavailable_or_denied', 'budget')
                or type(row['argument_fields_valid']) is not bool or type(row['workspace_id_supplied']) is not bool
                or row['workspace_recognized'] is not None and type(row['workspace_recognized']) is not bool
                or not isinstance(row['fields_present'], list) or len(row['fields_present']) > 32
                or any(not isinstance(field, str) or not WORD.fullmatch(field) for field in row['fields_present'])
                or contains_sensitive_material(_wire(row))):
            raise DiagnosticsError('Parent tool diagnostics are invalid.')
    return {'available': True, **{key: value[key] for key in ('total', 'truncated', 'errors')}}


def _browser(key, scope, value, claim_validated):
    if value is None:
        return {'available': False, 'calls': None, 'complete': False, 'observations': []}
    if not isinstance(value, dict):
        raise DiagnosticsError('Parent browser diagnostics are invalid.')
    from .work_browser import MAX_CALLS
    from .work_browser_policy import approved_url, WorkBrowserError
    calls, effect = value.get('calls'), value.get('effect_ordinal')
    if (not _number(calls) or calls > MAX_CALLS or not _number(effect) or effect > calls
            or type(value.get('cleanup_confirmed')) is not bool or type(value.get('uncertain')) is not bool
            or value.get('owned_tabs_remaining') is not None and not _number(value['owned_tabs_remaining'])
            or not isinstance(value.get('observations'), list)):
        raise DiagnosticsError('Parent browser diagnostics are invalid.')
    observations = value['observations']
    projected = []
    for item in observations[-MAX_OBSERVATIONS:]:
        try:
            url = approved_url(item['url'])
            if (not re.fullmatch(r'work-browser-[a-f0-9]{24}', item['source_id'])
                    or not HEX.fullmatch(item['dom_sha256']) or not _number(item['ordinal']) or not 1 <= item['ordinal'] <= calls
                    or not _number(item['effect_ordinal']) or item['effect_ordinal'] > item['ordinal']
                    or type(item['rendered']) is not bool or type(item['sign_in_visible']) is not bool
                    or not isinstance(item['checks'], list) or len(item['checks']) > 5):
                raise ValueError
            checks = []
            for check in item['checks']:
                if (not isinstance(check['text'], str) or not 1 <= len(check['text']) <= 512
                        or type(check['expected_present']) is not bool or type(check['observed_present']) is not bool
                        or check['status'] != ('passed' if check['expected_present'] == check['observed_present'] else 'failed')):
                    raise ValueError
                checks.append({'assertion_ref': _commit(key, scope, 'assertion', check['text']),
                    **{name: check[name] for name in ('expected_present', 'observed_present', 'status')}})
            projected.append({'observation_ref': _commit(key, scope, 'observation', item['source_id']),
                'url_ref': _commit(key, scope, 'url', url), 'host_category': 'staging' if (urlsplit(url).hostname or '').startswith('www') else 'work_console',
                'dom_ref': _commit(key, scope, 'dom', item['dom_sha256']),
                **{name: item[name] for name in ('ordinal', 'effect_ordinal', 'rendered', 'sign_in_visible')},
                'fresh': item['effect_ordinal'] == effect, 'checks': checks})
        except (KeyError, TypeError, ValueError, WorkBrowserError):
            raise DiagnosticsError('Parent browser observation is invalid.') from None
    # Parent failures contain fixed codes/effect states only; never raw errors.
    failures = []
    from .work_browser_policy import TOOLS, EFFECT_STATES
    raw_failures, failure_count = value.get('failures'), value.get('failure_count')
    if (not isinstance(raw_failures, list) or not _number(failure_count) or failure_count < len(raw_failures)):
        raise DiagnosticsError('Parent browser failures are invalid.')
    for row in raw_failures[-MAX_BROWSER_FAILURES:]:
        if (not isinstance(row, dict) or row.get('operation') not in TOOLS or not _number(row.get('ordinal')) or row['ordinal'] > calls
                or row.get('effect_state') not in EFFECT_STATES or row.get('error_code') not in BROWSER_CODES):
            raise DiagnosticsError('Parent browser failure is invalid.')
        failures.append({name: row[name] for name in ('operation', 'ordinal', 'error_code', 'effect_state')})
    truncated = len(observations) > len(projected) or failure_count > len(failures)
    return {'available': True, 'calls': calls, 'effect_ordinal': effect, 'observation_count': len(observations),
        'complete': not truncated, 'truncated': truncated, 'observations': projected, 'failures': failures,
        'failure_count': failure_count, 'failures_truncated': failure_count > len(failures),
        'cleanup_confirmed': value['cleanup_confirmed'], 'owned_tabs_remaining': value['owned_tabs_remaining'],
        'uncertain': value['uncertain'], 'terminal_claim_validated': claim_validated is True,
        'scope': 'observations_only_request_held'}


def _admitted(private_dir, request_id, run_id):
    path = Path(private_dir) / 'actions.sqlite3'
    action_state._regular(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        rows = db.execute("SELECT metadata FROM actions WHERE request=? AND kind='native' AND state IN ('pending','held') LIMIT ?",
            (hashlib.sha256(request_id.encode('utf-8')).hexdigest(), action_state.MAX_ACTIONS)).fetchall()
    values = [json.loads(row[0]) for row in rows]
    return any(isinstance(value, dict) and value.get('run') == run_id for value in values)


def retain(private_dir, request_id, run_id, *, objects, execution, browser=None, captures=None,
           claim_validated=False, tool_errors=None):
    """Called only after native action admission, before transient snapshots disappear."""
    try:
        if (not isinstance(request_id, str) or not 1 <= len(request_id) <= 512
                or not isinstance(run_id, str) or not re.fullmatch(r'[a-f0-9]{24}', run_id)
                or not _admitted(private_dir, request_id, run_id)):
            raise ValueError
        key = action_state.private_identity_key(private_dir, create=True)
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError
        scope = _commit(key, '', 'request', request_id)
        reference = _commit(key, scope, 'run', run_id)
        projected, count = [], 0
        for item in objects:
            count += 1
            if len(projected) >= MAX_OBJECTS:
                continue
            if item['plane'] not in ('local', 'owner_config', 'content_loss', 'remote') or not WORD.fullmatch(item['kind']):
                raise ValueError
            identity = item['identity']
            if not isinstance(identity, dict) or set(identity) - {'repository', 'name', 'path'}:
                raise ValueError
            safe_identity = {name: _identity(value) for name, value in identity.items()}
            projected.append({'object_ref': _commit(key, scope, 'object', [item['plane'], identity]),
                'plane': item['plane'], 'kind': item['kind'], 'identity': safe_identity,
                'identity_complete': (bool(safe_identity) and all(value is not None for value in safe_identity.values())
                    and item['kind'] not in ('truncated', 'scan_truncated', 'snapshot_truncated', 'repository_error', 'unavailable')),
                'before': _metadata(key, scope, item.get('before')), 'after': _metadata(key, scope, item.get('after'))})
        if (not isinstance(execution, dict) or set(execution) != {'result_available', 'returncode', 'audit_available', 'audit_complete',
                'completed_tools', 'successful_tools', 'pending_tools', 'events'}
                or any(type(execution[name]) is not bool for name in ('result_available', 'audit_available'))
                or execution['audit_complete'] is not None and type(execution['audit_complete']) is not bool
                or execution['returncode'] is not None and (type(execution['returncode']) is not int or abs(execution['returncode']) > 2**31)
                or any(execution[name] is not None and not _number(execution[name])
                       for name in ('completed_tools', 'successful_tools', 'pending_tools', 'events'))):
            raise ValueError
        captures = captures or {}
        if (not isinstance(captures, dict) or set(captures) - {'local_before', 'local_after', 'config_before', 'config_after'}
                or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in captures.values())):
            raise ValueError
        try:
            browser = _browser(key, scope, browser, claim_validated)
        except (DiagnosticsError, TypeError, KeyError):
            browser = {'available': True, 'complete': False, 'calls': None,
                       'observations': [], 'code': 'invalid_browser_evidence'}
        try:
            parent_errors = project_tool_errors(tool_errors)
        except (DiagnosticsError, TypeError, KeyError):
            parent_errors = {'available': False, 'total': None, 'truncated': False, 'errors': [], 'code': 'invalid_tool_evidence'}
        payload = {'version': VERSION, 'request_ref': scope, 'ref': reference, 'outcome': 'held', 'authority': False,
            'objects': projected, 'object_count': count,
            'truncated': (count > MAX_OBJECTS or parent_errors['truncated'] or browser.get('truncated', False)
                          or any(item['kind'] in ('truncated', 'scan_truncated', 'snapshot_truncated') for item in projected)),
            'execution': execution, 'browser': browser, 'captures': captures,
            'parent_tool_errors': parent_errors}
        payload['complete'] = (not payload['truncated'] and all(item['identity_complete'] for item in projected)
                               and (not browser['available'] or browser['complete']) and not parent_errors.get('code'))
        wire = _wire(payload)
        if len(wire.encode('ascii')) > MAX_BYTES:
            raise ValueError
        mac = _commit(key, scope, 'payload', payload)
        with action_state._database(private_dir) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS native_hold_diagnostics(ref TEXT PRIMARY KEY,request_ref TEXT NOT NULL,payload TEXT NOT NULL,mac TEXT NOT NULL)')
            prior = db.execute('SELECT payload,mac FROM native_hold_diagnostics WHERE ref=?', (reference,)).fetchone()
            if prior is not None:
                if tuple(prior) != (wire, mac):
                    raise ValueError
            else:
                if db.execute('SELECT count(*) FROM native_hold_diagnostics').fetchone()[0] >= MAX_RECORDS:
                    raise ValueError
                action_state._admit(db, MAX_BYTES + 4096)
                db.execute('INSERT INTO native_hold_diagnostics VALUES (?,?,?,?)', (reference, scope, wire, mac))
        return summary(payload)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return {'version': VERSION, 'available': False, 'complete': False, 'code': 'diagnostics_unavailable'}


def summary(payload):
    return {'version': VERSION, 'available': True, 'complete': payload['complete'], 'ref': payload['ref'],
            'object_count': payload['object_count'], 'retained_objects': len(payload['objects']), 'truncated': payload['truncated']}


def load(private_dir, request_id, reference):
    """Owner-private readback; no model tool exposes this mapping, no retry authority."""
    try:
        key = action_state.private_identity_key(private_dir, create=False)
        if not isinstance(key, bytes) or len(key) != 32 or not isinstance(reference, str) or not HEX.fullmatch(reference):
            raise ValueError
        scope = _commit(key, '', 'request', request_id)
        path = Path(private_dir) / 'actions.sqlite3'
        action_state._regular(path)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            row = db.execute('SELECT request_ref,payload,mac FROM native_hold_diagnostics WHERE ref=?', (reference,)).fetchone()
        if row is None or row[0] != scope or not isinstance(row[1], str) or len(row[1].encode('utf-8')) > MAX_BYTES:
            raise ValueError
        payload = json.loads(row[1])
        if (not isinstance(payload, dict) or payload.get('version') != VERSION or payload.get('ref') != reference or payload.get('request_ref') != scope
                or payload.get('outcome') != 'held' or payload.get('authority') is not False
                or not hmac.compare_digest(row[2], _commit(key, scope, 'payload', payload))):
            raise ValueError
        return payload
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise DiagnosticsError('Held diagnostic evidence is unavailable; the attempt remains held.') from None
