"""Offline local-owner retirement; historical attempts and unknown effects survive.

This is not an AI tool. Both application locks and independently verified process
quiescence are required by the operator. Retirement cannot replay an old request.
"""
from contextlib import ExitStack, closing, contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from . import execution_state as execution
from .profiles import state_directory
from .state import InstanceLock, StateError


VERSION = 1
TABLE = 'execution_retirements'
MAX_RECORDS = 128
MAX_SELECTED = 16
MAX_RECORD_BYTES = 16384
RECORD_KEYS = frozenset(('version', 'operation', 'disposition', 'outcome', 'request_ref', 'profile_ref',
    'sender_ref', 'conversation_ref', 'ingestion_boundary', 'snapshot_sha256', 'authorization_ref',
    'quiescence_ref', 'retired_at'))


class RecoveryError(ValueError):
    def __init__(self):
        super().__init__('Historical execution recovery requires checked local-owner evidence.')


def _wire(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def _digest(value):
    return hashlib.sha256(_wire(value).encode('ascii')).hexdigest()


def _hex(value):
    return isinstance(value, str) and execution.HEX.fullmatch(value) is not None


def _mac(record, binding):
    return hmac.new(bytes.fromhex(binding['token']), _wire(record).encode('ascii'), hashlib.sha256).hexdigest()


def _trigger_definitions():
    definitions = {}
    for table in ('actions', 'attempts'):
        for operation in ('INSERT', 'UPDATE', 'DELETE'):
            name = f'execution_retired_{table}_{operation.lower()}'
            operands = (('NEW',) if operation == 'INSERT' else ('OLD',) if operation == 'DELETE' else ('OLD', 'NEW'))
            condition = ' OR '.join(f'EXISTS(SELECT 1 FROM {TABLE} WHERE request_ref={item}.request)' for item in operands)
            definitions[name] = (f'CREATE TRIGGER {name} BEFORE {operation} ON {table} WHEN {condition} '
                                  "BEGIN SELECT RAISE(ABORT,'Retired execution identity is immutable'); END")
    for operation in ('UPDATE', 'DELETE'):
        name = 'execution_retirements_' + operation.lower()
        definitions[name] = (f'CREATE TRIGGER {name} BEFORE {operation} ON {TABLE} '
                              "BEGIN SELECT RAISE(ABORT,'Retirement evidence is immutable'); END")
    return definitions


def _install(db):
    db.execute(f'CREATE TABLE IF NOT EXISTS {TABLE}(request_ref TEXT PRIMARY KEY, record TEXT NOT NULL, signature TEXT NOT NULL)')
    for name, sql in _trigger_definitions().items():
        present = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        if present is None:
            db.execute(sql)
        elif present[0].rstrip(';') != sql:
            raise RecoveryError()


def _bindings(config_path):
    config_path = execution._safe(Path(config_path).absolute(), maximum=128 * 1024)
    raw = config_path.read_bytes()
    config = json.loads(raw)
    if not isinstance(config, dict):
        raise RecoveryError()
    root = execution._root(state_directory(config_path, config))
    action_root = root / 'actions'
    binding = execution._binding(action_root / execution.BINDING_FILE)
    if (execution._binding(execution._anchor(action_root)) != binding
            or Path(binding['delivery']).absolute() != (root / 'delivery.sqlite3').absolute()):
        raise RecoveryError()
    return config_path, root, binding, hashlib.sha256(raw).hexdigest()


@contextmanager
def _operator_locks(config_path):
    config_path = execution._safe(Path(config_path).absolute(), maximum=128 * 1024)
    with ExitStack() as stack:
        for name in ('desktop.lock', 'worker.lock'):
            path = config_path.parent / name
            if path.exists():execution._safe(path)
            stack.enter_context(InstanceLock(path))
        yield config_path


def _snapshot(actions, store, request_ref, binding):
    if not _hex(request_ref):
        raise RecoveryError()
    scope = execution._scope(store, request_ref, binding['epoch'])
    message = store.execute('SELECT state FROM messages WHERE key=?', (scope['source_key'],)).fetchone()
    if message is None or message['state'] not in ('sent', 'rejected', 'ignored', 'draft'):
        raise RecoveryError()
    attempt = actions.execute('SELECT request,created,mode FROM attempts WHERE request=?', (request_ref,)).fetchone()
    rows = actions.execute('SELECT request,ordinal,kind,state,metadata,receipt,updated,reason '
                           'FROM actions WHERE request=? ORDER BY ordinal LIMIT 65', (request_ref,)).fetchall()
    if (attempt is None or attempt['mode'] != 'native' or not 1 <= len(rows) <= 64
            or any(row['kind'] != 'native' or row['state'] != 'held' for row in rows)):
        raise RecoveryError()
    from .action_state import _metadata
    for row in rows:
        _metadata('native', json.loads(row['metadata']))
    sequence = store.execute('SELECT rowid FROM request_scopes WHERE request_ref=?', (request_ref,)).fetchone()[0]
    value = {'attempt': dict(attempt), 'actions': [dict(row) for row in rows], 'scope': dict(scope),
             'scope_sequence': sequence}
    return {'request_ref': request_ref, 'sender_ref': scope['sender_ref'],
            'conversation_ref': scope['conversation_ref'], 'snapshot_sha256': _digest(value)}


def read_retirements(actions, store, binding):
    """Authenticate all additive records and unchanged historical before-images."""
    if not actions.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        if actions.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name LIKE 'execution_retired_%'").fetchone():
            raise RecoveryError()
        return {}
    for name, sql in _trigger_definitions().items():
        actual = actions.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        if actual is None or actual[0].rstrip(';') != sql:
            raise RecoveryError()
    rows = actions.execute(f'SELECT request_ref,record,signature FROM {TABLE} ORDER BY request_ref LIMIT ?',
                           (MAX_RECORDS + 1,)).fetchall()
    if len(rows) > MAX_RECORDS:
        raise RecoveryError()
    result = {}
    for row in rows:
        if not isinstance(row['record'], str) or len(row['record'].encode('utf-8')) > MAX_RECORD_BYTES:
            raise RecoveryError()
        record = json.loads(row['record'])
        if (not isinstance(record, dict) or set(record) != RECORD_KEYS or record['version'] != VERSION
                or record['disposition'] != 'retired_unknown' or record['outcome'] != 'unknown'
                or record['request_ref'] != row['request_ref']
                or record['profile_ref'] != execution._digest(binding['epoch'])
                or type(record['ingestion_boundary']) is not int or record['ingestion_boundary'] < 1
                or type(record['retired_at']) not in (float, int) or not 0 < record['retired_at'] < 10**12
                or not all(_hex(record[k]) for k in ('operation', 'request_ref', 'profile_ref', 'sender_ref',
                    'conversation_ref', 'snapshot_sha256', 'authorization_ref', 'quiescence_ref'))
                or not _hex(row['signature']) or not hmac.compare_digest(row['signature'], _mac(record, binding))):
            raise RecoveryError()
        before = _snapshot(actions, store, record['request_ref'], binding)
        if any(record[key] != before[key] for key in before):
            raise RecoveryError()
        result[row['request_ref']] = record
    return result


def _delivery_clear(store, selected, binding):
    pairs = {(execution._scope(store, ref, binding['epoch'])['sender_ref'],
              execution._scope(store, ref, binding['epoch'])['conversation_ref']) for ref in selected}
    for table, key, states in (('messages', 'key', ('generating', 'sending', 'uncertain')),
                                ('progress', 'message_key', ('sending', 'uncertain'))):
        marks = ','.join('?' for _ in states)
        rows = store.execute(f'SELECT {key} FROM {table} WHERE state IN ({marks}) LIMIT ?',
                             (*states, execution.MAX_SCAN + 1)).fetchall()
        if len(rows) > execution.MAX_SCAN:
            raise RecoveryError()
        for row in rows:
            scope = execution._scope(store, execution._digest(row[0]), binding['epoch'])
            if (scope['sender_ref'], scope['conversation_ref']) in pairs:
                raise RecoveryError()


def _plan(config_path, request_refs, authorization_ref, operation):
    if (not isinstance(request_refs, (tuple, list)) or not 1 <= len(request_refs) <= MAX_SELECTED
            or len(set(request_refs)) != len(request_refs) or not all(_hex(ref) for ref in request_refs)
            or not _hex(authorization_ref) or not _hex(operation)):
        raise RecoveryError()
    config_path, root, binding, config_sha = _bindings(config_path)
    with execution._read(binding['delivery']) as store, execution._read(root / 'actions/actions.sqlite3') as actions:
        known = dict(actions.execute('SELECT key,value FROM execution_binding'))
        if (known != {key: str(value) for key, value in binding.items()}
                or execution._metadata(store, 'execution_binding') != binding['token']
                or execution._metadata(store, 'execution_epoch') != binding['epoch']):
            raise RecoveryError()
        _delivery_clear(store, request_refs, binding)
        records = read_retirements(actions, store, binding)
        snapshots = [_snapshot(actions, store, ref, binding) for ref in sorted(request_refs)]
        boundary = store.execute('SELECT MAX(rowid) FROM request_scopes').fetchone()[0]
        already = [ref for ref in request_refs if ref in records]
        if already and len(already) != len(request_refs):
            raise RecoveryError()
        if already:
            originals = [records[ref] for ref in sorted(request_refs)]
            if any(item['operation'] != operation or item['authorization_ref'] != authorization_ref for item in originals):
                raise RecoveryError()
            boundary = originals[0]['ingestion_boundary']
    return {'version': VERSION, 'operation': operation, 'authorization_ref': authorization_ref,
            'config_sha256': config_sha, 'profile_ref': execution._digest(binding['epoch']),
            'ingestion_boundary': boundary, 'requests': snapshots, 'already_applied': bool(already)}


def plan_retirement(config_path, request_refs, authorization_ref, *, operation=None):
    """Read-only bounded plan; an apply still rechecks all facts under both locks."""
    try:
        return _plan(config_path, request_refs, authorization_ref, operation or secrets.token_hex(32))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise RecoveryError() from None


def _backup(source, destination):
    execution._root(destination.parent)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    os.close(descriptor)
    execution._safe(destination, allow_empty=True)
    with closing(sqlite3.connect(destination.as_uri() + '?mode=rw', uri=True)) as target:
        source.backup(target)
    execution._safe(destination)


def apply_retirement(config_path, plan, quiescence_ref):
    """Explicit operator mutation, never invoked by a worker or model dispatcher.

    The operator supplies a hash of the independently checked exact-process stop
    receipt. The locks exclude all application jobs throughout backup and commit.
    """
    try:
        config_path = execution._safe(Path(config_path).absolute(), maximum=128 * 1024)
        if not isinstance(plan, dict) or not _hex(quiescence_ref):
            raise RecoveryError()
        with _operator_locks(config_path):
            refs = [item['request_ref'] for item in plan['requests']]
            current = _plan(config_path, refs, plan['authorization_ref'], plan['operation'])
            if {**current, 'already_applied': plan.get('already_applied')} != plan:
                raise RecoveryError()
            config_path, root, binding, config_sha = _bindings(config_path)
            if current['already_applied']:
                return {'status': 'already_retired', 'operation': plan['operation'], 'count': len(refs),
                        'outcome': 'unknown', 'replay_permitted': False}
            ledger = execution._safe(root / 'actions/actions.sqlite3')
            # Keep failed backups as evidence without making a rolled-back
            # operation permanently unresumable at its fixed O_EXCL filenames.
            backup_root = (root / 'execution-recovery-backups' / plan['operation']
                           / ('attempt-' + secrets.token_hex(16)))
            with execution._read(binding['delivery']) as store, execution._read(ledger) as actions:
                _backup(store, backup_root / 'delivery.sqlite3')
                _backup(actions, backup_root / 'actions.sqlite3')
            with execution._read(binding['delivery']) as store, closing(sqlite3.connect(
                    ledger.as_uri() + '?mode=rw', uri=True, timeout=1)) as actions:
                actions.row_factory = sqlite3.Row
                with actions:
                    actions.execute('BEGIN IMMEDIATE')
                    if (hashlib.sha256(config_path.read_bytes()).hexdigest() != config_sha
                            or store.execute('SELECT MAX(rowid) FROM request_scopes').fetchone()[0] != plan['ingestion_boundary']
                            or execution._metadata(store, 'execution_binding') != binding['token']):
                        raise RecoveryError()
                    _delivery_clear(store, refs, binding)
                    if [_snapshot(actions, store, ref, binding) for ref in sorted(refs)] != plan['requests']:
                        raise RecoveryError()
                    if read_retirements(actions, store, binding):
                        # Existing independent recoveries are valid; never alter them.
                        pass
                    _install(actions)
                    if actions.execute(f'SELECT COUNT(*) FROM {TABLE}').fetchone()[0] + len(refs) > MAX_RECORDS:
                        raise RecoveryError()
                    for item in plan['requests']:
                        record = {**item, 'version': VERSION, 'operation': plan['operation'],
                            'profile_ref': plan['profile_ref'], 'ingestion_boundary': plan['ingestion_boundary'],
                            'authorization_ref': plan['authorization_ref'], 'quiescence_ref': quiescence_ref,
                            'retired_at': time.time(), 'disposition': 'retired_unknown', 'outcome': 'unknown'}
                        actions.execute(f'INSERT INTO {TABLE}(request_ref,record,signature) VALUES (?,?,?)',
                                        (item['request_ref'], _wire(record), _mac(record, binding)))
                    read_retirements(actions, store, binding)
            return {'status': 'retired_unknown', 'operation': plan['operation'], 'count': len(refs),
                    'outcome': 'unknown', 'replay_permitted': False, 'original_rows_preserved': True,
                    'ingestion_boundary': plan['ingestion_boundary']}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, StateError):
        raise RecoveryError() from None


def create_verification_request(config_path, operation, question):
    """Create one fresh local-only draft; it never queues or sends a Teams message.

    Its identity is bound to the explicit operator recovery. The installed brain
    may execute it separately; ordinary historical requests stay untouched.
    """
    from .privacy import blocks_request, contains_sensitive_material
    from .state import Store
    from datetime import datetime, timezone
    try:
        if (not _hex(operation) or not isinstance(question, str) or not 1 <= len(question) <= 8000
                or blocks_request(question) or contains_sensitive_material(question)):
            raise RecoveryError()
        with _operator_locks(config_path) as path:
            _, root, binding, _ = _bindings(path)
            with execution._read(binding['delivery']) as reader, execution._read(root / 'actions/actions.sqlite3') as actions:
                records = [value for value in read_retirements(actions, reader, binding).values()
                           if value['operation'] == operation]
                pairs = {(item['sender_ref'], item['conversation_ref']) for item in records}
                if not records or len(pairs) != 1:
                    raise RecoveryError()
                scope = execution._scope(reader, records[0]['request_ref'], binding['epoch'])
                original = reader.execute('SELECT sender,conversation,destination FROM messages WHERE key=?',
                                          (scope['source_key'],)).fetchone()
                if original is None:raise RecoveryError()
                sender, conversation, destination = tuple(original)
            identity = 'owner-verification-' + operation
            key = execution._digest(conversation + '\0' + identity)
            marker = {'version': VERSION, 'operation': operation, 'authorization_ref': records[0]['authorization_ref'],
                      'request_key': key, 'question_sha256': hashlib.sha256(question.encode('utf-8')).hexdigest()}
            with closing(Store(root / 'delivery.sqlite3')) as store:
                previous = store.get(key)
                if previous is not None:
                    saved = store.get_meta('operator-verification:' + key)
                    if (saved != _wire({'record': marker, 'signature': _mac(marker, binding)})
                            or previous['question'] != question or previous['sender'] != sender
                            or previous['conversation'] != conversation or previous['state'] != 'draft'):
                        raise RecoveryError()
                else:
                    with store.db:
                        store._ingest_record(conversation, {'id': identity, 'sender': sender, 'sender_name': 'Local owner',
                            'question': question, 'created': datetime.now(timezone.utc).isoformat(),
                            'destination': json.loads(destination), 'parent_key': None, 'parent_known': True})
                        store.db.execute("UPDATE messages SET state='draft' WHERE key=?", (key,))
                        store.db.execute('INSERT INTO metadata(key,value) VALUES (?,?)',
                            ('operator-verification:' + key, _wire({'record': marker, 'signature': _mac(marker, binding)})))
                context = execution.inspect_context(root / 'actions', key, sender)
                if context['read_only']:
                    raise RecoveryError()
                return {'status': 'fresh_verification_draft', 'request_key': key, 'operation': operation,
                        'teams_send_queued': False, 'execution_admitted': True}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, StateError):
        raise RecoveryError() from None
