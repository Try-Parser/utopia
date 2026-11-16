"""Bounded metadata-only saved-memory exclusions and durable native capture state."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets

from .native_audit import _exclusive, _regular, NativeAuditError
from .evidence_continuity import memory_evidence

MAX_ENTRIES = 5000
MAX_BYTES = 2 * 1024 * 1024
MAX_PENDING_BYTES = 2 * 1024 * 1024
MAX_WITNESS_BYTES = 1024
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_NAMESPACE = re.compile(r'codex-db:[0-9a-f]{64}\Z')
_ROW = re.compile(r'codex-row:([0-9a-f]{64}):[0-9a-f]{64}\Z')


class MemoryStateError(OSError):
    pass


def namespace(database):
    path = Path(database).absolute()
    return 'codex-db:' + hashlib.sha256(os.path.normcase(str(path)).encode('utf-8')).hexdigest()


def row_key(scope, identity):
    return 'codex-row:' + scope.split(':', 1)[1] + ':' + hashlib.sha256(identity.encode('utf-8')).hexdigest()


def _empty():
    return {'version': 2, 'entries': [], 'blocked': [], 'global': False}


def _closed():
    return {**_empty(), 'global': True}


def _pairs(values):
    if not isinstance(values, list) or len(values) > MAX_ENTRIES:
        raise ValueError
    result = []
    for item in values:
        if (not isinstance(item, list) or len(item) != 2 or not all(isinstance(part, str) for part in item)
                or not 0 < len(item[0]) <= 4096 or any(ord(char) < 32 for char in item[0])
                or item[1] != '*' and not _SHA.fullmatch(item[1])):
            raise ValueError
        result.append([os.path.normcase(item[0]), item[1]])
    return list({tuple(item): item for item in result}.values())


def _read(path, maximum):
    _regular(path)
    if not path.exists():
        return None
    before = path.stat()
    if before.st_size > maximum:
        raise ValueError
    with path.open('rb') as handle:
        opened = os.fstat(handle.fileno())
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError
        raw = handle.read(maximum + 1)
    _regular(path)
    after = path.stat()
    if len(raw) > maximum or (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (
            after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size):
        raise ValueError
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:raise ValueError
            result[key] = value
        return result
    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique)


def pending_path(target):
    return target.with_name(target.name + '.pending.json')


def _target_binding(target):
    return hashlib.sha256(os.path.normcase(str(target.absolute())).encode('utf-8')).hexdigest()


def witness_path(target):
    return target.with_name('memory-provenance-registration-' + _target_binding(target) + '.json')


def _registry(target):
    try:
        value = _read(target, MAX_BYTES)
        if value is None:
            return 'absent', _empty()
        if isinstance(value, list):
            pairs = _pairs(value)
            return 'legacy', {**_empty(), 'entries': pairs, 'global': ['*', '*'] in pairs}
        if (not isinstance(value, dict) or set(value) != {'version', 'entries', 'blocked', 'global'}
                or type(value['version']) is not int or value['version'] != 2 or type(value['global']) is not bool
                or not isinstance(value['blocked'], list) or len(value['blocked']) > MAX_ENTRIES
                or not all(isinstance(scope, str) and (scope in ('codex:*', 'claude:*') or _NAMESPACE.fullmatch(scope))
                           for scope in value['blocked'])):
            raise ValueError
        return 'v2', {**value, 'entries': _pairs(value['entries']), 'blocked': sorted(set(value['blocked']))}
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, NativeAuditError):
        return 'invalid', _closed()


def _capture(value):
    if (not isinstance(value, dict) or set(value) != {'namespace', 'status', 'rows'}
            or not isinstance(value['namespace'], str) or not _NAMESPACE.fullmatch(value['namespace'])
            or value['status'] not in ('complete', 'absent', 'incomplete') or not isinstance(value['rows'], dict)
            or len(value['rows']) > MAX_ENTRIES or value['status'] != 'complete' and value['rows']):
        raise ValueError
    prefix = 'codex-row:' + value['namespace'].split(':', 1)[1] + ':'
    if not all(isinstance(key, str) and key.startswith(prefix) and _ROW.fullmatch(key)
               and isinstance(digest, str) and _SHA.fullmatch(digest) for key, digest in value['rows'].items()):
        raise ValueError
    return value


def _pending(target):
    value = _read(pending_path(target), MAX_PENDING_BYTES)
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {'version', 'captures'} or type(value['version']) is not int or value['version'] != 1
            or not isinstance(value['captures'], dict) or len(value['captures']) > 4):
        raise ValueError
    for scope, entry in value['captures'].items():
        if (not isinstance(entry, dict) or set(entry) != {'token', 'before'}
                or not isinstance(entry['token'], str) or not re.fullmatch(r'[0-9a-f]{32}', entry['token'])
                or _capture(entry['before'])['namespace'] != scope):
            raise ValueError
    return value


def _atomic(path, value, maximum):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    if len(raw) > maximum:
        raise MemoryStateError('Memory provenance exceeded its bound.')
    _regular(path)
    temporary = path.with_name(path.name + '.' + secrets.token_hex(12) + '.tmp')
    try:
        with temporary.open('xb') as handle:
            handle.write(raw);handle.flush();os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:temporary.unlink(missing_ok=True)
        except OSError:pass


@contextmanager
def _locked(target):
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _exclusive(target.with_name(target.name + '.lock'), timeout=2):
            yield
    except (OSError, ValueError, NativeAuditError):
        raise MemoryStateError('Saved-memory provenance is unavailable.') from None


def _fits(state):
    return len(state['entries']) + len(state['blocked']) <= MAX_ENTRIES and len(json.dumps(state).encode()) <= MAX_BYTES


def _merge(state, additions=(), blocked=()):
    if state['global']:
        return _closed()
    result = {**state, 'entries': _pairs(state['entries']), 'blocked': sorted(set(state['blocked']) | set(blocked))}
    pairs = {tuple(pair) for pair in result['entries']}
    scopes = list(dict.fromkeys(blocked))
    for number, (key, digest, scope) in enumerate(additions):
        if number > 2 * MAX_ENTRIES:return _closed()
        if scope not in scopes:scopes.append(scope)
        if scope not in result['blocked']:
            pairs.add((os.path.normcase(key), digest))
    result['entries'] = [list(pair) for pair in sorted(pairs)]
    for scope in scopes:
        if not _fits(result):
            result['blocked'] = sorted(set(result['blocked']) | {scope})
            if _NAMESPACE.fullmatch(scope):
                prefix = 'codex-row:' + scope.split(':', 1)[1] + ':'
                result['entries'] = [item for item in result['entries'] if not item[0].startswith(prefix)]
            elif scope == 'codex:*':
                result['entries'] = [item for item in result['entries'] if not item[0].startswith('codex-row:')]
            elif scope == 'claude:*':
                result['entries'] = [item for item in result['entries'] if '#' in item[0] or item[0].startswith('codex-')]
    return result if _fits(result) else _closed()


def _continuity(target):
    """Called under the registry lock, before any reader or writer adopts state."""
    registry_kind, state = _registry(target)
    try:
        pending = _pending(target)
        pending_kind = 'absent' if pending is None else 'valid'
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, NativeAuditError):
        pending, pending_kind = None, 'invalid'
    expected = {'version': 1, 'target': _target_binding(target)}
    try:
        witness = _read(witness_path(target), MAX_WITNESS_BYTES)
        if witness is not None and (not isinstance(witness, dict) or set(witness) != set(expected)
                or type(witness['version']) is not int or witness != expected):
            raise ValueError
        witness_kind = 'absent' if witness is None else 'valid'
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, NativeAuditError):
        witness_kind = 'invalid'
    decision = memory_evidence(registry_kind, pending_kind, witness_kind)
    if decision == 'restrict':
        # Missing registry history may include Claude exclusions too. A retained
        # valid registry permits unaffected Claude records, but never new Codex trust.
        state = _merge(state, blocked=['codex:*']) if registry_kind in ('legacy', 'v2') else _closed()
        if witness_kind == 'absent':
            _atomic(witness_path(target), expected, MAX_WITNESS_BYTES)
        _atomic(target, state, MAX_BYTES)
        # Do not replace missing/corrupt evidence or install a new before-map.
        # A later valid pair must still retain the durable denial just published.
        return state, None
    if witness_kind == 'absent':
        # Register first: an interrupted publication cannot later look like new use.
        _atomic(witness_path(target), expected, MAX_WITNESS_BYTES)
    if decision in ('bootstrap', 'migrate'):
        _atomic(target, state, MAX_BYTES)
        pending = {'version': 1, 'captures': {}}
        _atomic(pending_path(target), pending, MAX_PENDING_BYTES)
    return state, pending


def _exclusions(state):
    if state['global']:
        return {('*', '*')}
    result = {tuple(item) for item in state['entries']} | {(scope, '*') for scope in state['blocked']}
    # An old relative SQLite alias has no durable working-directory identity.
    # It may deny content, but it cannot be silently reinterpreted as new trust.
    if any('#' in key and Path(key.rsplit('#', 1)[0]).name == 'memories_1.sqlite'
           and not Path(key.rsplit('#', 1)[0]).is_absolute() for key, _ in result):
        result.add(('codex:*', '*'))
    return result


def exclusions(target):
    return policy(target)[0]


def append(target, additions=(), blocked=()):
    with _locked(target):
        state, _ = _continuity(target)
        state = _merge(state, additions, blocked)
        _atomic(target, state, MAX_BYTES)


def policy(target):
    with _locked(target):
        state, pending = _continuity(target)
        return _exclusions(state), pending


def allowed(target, record, *, evidence=None):
    blocked, pending = evidence if evidence is not None else policy(target)
    scope = record.get('_namespace', 'claude:*')
    if (('*', '*') in blocked or (scope, '*') in blocked
            or scope.startswith('codex-db:') and ('codex:*', '*') in blocked):
        return False
    identities = [(record['path'], record['sha256'])]
    if '_legacy_path' in record:
        identities.append((record['_legacy_path'], record['_legacy_sha256']))
    if any((os.path.normcase(key), digest) in blocked or (os.path.normcase(key), '*') in blocked for key, digest in identities):
        return False
    if scope.startswith('codex-db:'):
        if pending is None:return False
        capture = pending['captures'].get(scope)
        if capture is not None:
            before = capture['before']
            return before['status'] == 'complete' and before['rows'].get(record['path']) == record['sha256']
    return True


def changes(before, after):
    before, after = _capture(before), _capture(after)
    if before['namespace'] != after['namespace']:
        raise ValueError('Memory source changed.')
    scope = before['namespace']
    if 'incomplete' in (before['status'], after['status']):
        return [{'kind': 'codex_memory', 'namespace': scope, 'path': scope, 'change': 'unavailable', 'sha256': '*'}]
    old, new = before['rows'], after['rows']
    return [{'kind': 'codex_memory', 'namespace': scope, 'path': key,
             'change': 'added' if key not in old else 'removed' if key not in new else 'modified',
             'sha256': new.get(key, old.get(key))}
            for key in sorted(set(old) | set(new)) if old.get(key) != new.get(key)]


def _apply(state, delta):
    additions, blocked = [], []
    for item in delta:
        if item['change'] == 'unavailable':blocked.append(item['namespace'])
        else:additions.append((item['path'], item['sha256'], item['namespace']))
    return _merge(state, additions, blocked)


def begin(target, before):
    before = _capture(before)
    scope, token = before['namespace'], secrets.token_hex(16)
    with _locked(target):
        state, pending = _continuity(target)
        if pending is None:
            return None
        previous = pending['captures'].get(scope)
        if previous is not None:
            state = _apply(state, changes(previous['before'], before))
        if before['status'] == 'incomplete':state = _merge(state, blocked=[scope])
        # Publishing state first makes an established pending file an anchor for a lost registry.
        _atomic(target, state, MAX_BYTES)
        pending['captures'][scope] = {'token': token, 'before': before}
        try:_atomic(pending_path(target), pending, MAX_PENDING_BYTES)
        except MemoryStateError:
            _atomic(target, _merge(state, blocked=[scope]), MAX_BYTES)
            return None
    return token


def finish(target, before, after, token):
    before, after = _capture(before), _capture(after)
    scope = before['namespace']
    with _locked(target):
        state, pending = _continuity(target)
        try:
            if pending is None:raise ValueError
            capture = pending['captures'].get(scope)
            if capture is None or capture['token'] != token or capture['before'] != before:
                raise ValueError
        except (OSError, ValueError, TypeError, NativeAuditError):
            _atomic(target, _merge(state, blocked=[scope]), MAX_BYTES)
            return 0
        delta = changes(before, after)
        state = _apply(state, delta)
        _atomic(target, state, MAX_BYTES)
        del pending['captures'][scope]
        _atomic(pending_path(target), pending, MAX_PENDING_BYTES)
    return len(delta)
