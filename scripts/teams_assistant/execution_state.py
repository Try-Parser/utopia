"""Coordinator-owned prior execution evidence, independent of model narration.

Registration binding and immutable request scopes are durable. Inspection never
creates a missing ledger or rewrites an old outcome. Unknown evidence restricts.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time


VERSION = 1
MAX_SCAN = 4096
MAX_CONTEXT = 128
MAX_DB_BYTES = 128 * 1024 * 1024
MAX_SECONDS = 5
MAX_ANCESTRY = 32
BINDING_FILE = 'execution-binding.json'
ERROR = 'Prior execution state requires read-only reconciliation.'
HEX = re.compile(r'[0-9a-f]{64}\Z')
ACTION_STATES = {'pending', 'held', 'failed', 'completed', 'not_started', 'discarded'}
ACTION_KINDS = {'native', 'edit', 'check', 'atlassian', 'jenkins', 'jenkins_annotation'}
UNRESOLVED = {'pending', 'held', 'failed', 'sending', 'uncertain', 'generating'}


class ExecutionStateError(ValueError):
    def __init__(self):super().__init__(ERROR)


def permits_fresh_request(current_ref, dependency_refs, ingestion_sequence, retirement):
    """Retiring history never admits its exact request, ancestry or pre-boundary work."""
    if (not isinstance(current_ref, str) or not isinstance(dependency_refs, (tuple, list, set))
            or type(ingestion_sequence) is not int or ingestion_sequence < 1
            or not isinstance(retirement, dict)
            or retirement.get('disposition') != 'retired_unknown'
            or type(retirement.get('ingestion_boundary')) is not int
            or retirement['ingestion_boundary'] < 1):
        return False
    retired = retirement.get('request_ref')
    if not isinstance(retired, str) or not retired or current_ref == retired or retired in dependency_refs:
        return False
    return ingestion_sequence > retirement['ingestion_boundary']


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _identity(value):
    return (isinstance(value, str) and 0 < len(value) <= 512
            and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def _safe(path, *, exists=True, maximum=MAX_DB_BYTES, allow_empty=False):
    path = Path(path)
    if not path.is_absolute():raise ExecutionStateError()
    for part in (path, *path.parents):
        try:info = part.stat(follow_symlinks=False)
        except FileNotFoundError:
            if part == path and not exists:continue
            raise
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ExecutionStateError()
    if exists:
        info = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not (0 if allow_empty else 1) <= info.st_size <= maximum):
            raise ExecutionStateError()
    return path


def _root(path):
    path = Path(path)
    if not path.is_absolute():raise ExecutionStateError()
    for part in (path, *path.parents):
        try:info = part.stat(follow_symlinks=False)
        except FileNotFoundError:continue
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ExecutionStateError()
    return path


def _anchor(root):
    return root.parent/('execution-registration-'+_digest(str(root))+'.json')


@contextmanager
def _read(path):
    path = _safe(path)
    for suffix in ('-wal', '-shm', '-journal'):
        side = Path(str(path)+suffix)
        if side.exists():_safe(side, maximum=MAX_DB_BYTES, allow_empty=True)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        deadline = time.monotonic()+MAX_SECONDS
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        yield db


def _metadata(db, key):
    row = db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
    return row[0] if row else None


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS request_scopes(
        request_ref TEXT PRIMARY KEY, source_key TEXT NOT NULL UNIQUE,
        sender_ref TEXT NOT NULL, conversation_ref TEXT NOT NULL, profile_epoch TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS request_contexts(
        source_key TEXT PRIMARY KEY, parent_key TEXT, known INTEGER NOT NULL CHECK(known IN (0,1)))''')


def remember_scope(db, key, sender, conversation):
    """Called only by Store ingestion/migration, never with model-supplied metadata."""
    epoch = _metadata(db, 'execution_epoch')
    if epoch is None:return
    if not HEX.fullmatch(epoch) or not all(_identity(item) for item in (key, sender, conversation)):
        raise ExecutionStateError()
    values = (_digest(key), key, _digest(sender), _digest(conversation), epoch)
    old = db.execute('SELECT request_ref,source_key,sender_ref,conversation_ref,profile_epoch FROM request_scopes WHERE request_ref=?',
                     (values[0],)).fetchone()
    if old is not None and tuple(old) != values:raise ExecutionStateError()
    db.execute('INSERT OR IGNORE INTO request_scopes VALUES (?,?,?,?,?)', values)


def remember_parent(db, key, parent_key, *, known=True):
    """Bind an authenticated source's exact bot-receipt dependency; never model input."""
    if type(known) is not bool or not _identity(key) or parent_key is not None and (not _identity(parent_key) or key == parent_key):
        raise ExecutionStateError()
    current = db.execute('SELECT conversation FROM messages WHERE key=?', (key,)).fetchone()
    if current is None:raise ExecutionStateError()
    if parent_key is not None:
        parent = db.execute('SELECT conversation FROM messages WHERE key=?', (parent_key,)).fetchone()
        if parent is None or current[0] != parent[0]:raise ExecutionStateError()
    old = db.execute('SELECT parent_key,known FROM request_contexts WHERE source_key=?', (key,)).fetchone()
    if old is not None and (old[1] == 1 or old[0] is not None) and old[0] != parent_key:raise ExecutionStateError()
    db.execute('''INSERT INTO request_contexts VALUES (?,?,?) ON CONFLICT(source_key)
                  DO UPDATE SET parent_key=excluded.parent_key,known=excluded.known''', (key,parent_key,int(known)))


def related_scopes(store, source_key, epoch, deadline):
    """Trusted durable ancestry, independent of the participant currently replying."""
    scopes, seen, complete = [], set(), True
    while source_key is not None:
        if time.monotonic() >= deadline or source_key in seen or len(seen) >= MAX_ANCESTRY:
            raise ExecutionStateError()
        seen.add(source_key)
        known = _scope(store, _digest(source_key), epoch)
        if scopes and known['conversation_ref'] != scopes[0]['conversation_ref']:raise ExecutionStateError()
        scopes.append(known)
        link = store.execute('SELECT parent_key,known FROM request_contexts WHERE source_key=?', (source_key,)).fetchone()
        if link is None:return scopes,False
        if link['known'] not in (0,1):raise ExecutionStateError()
        if link['known']!=1:complete=False
        source_key = link['parent_key']
        if source_key is not None and not _identity(source_key):raise ExecutionStateError()
    return scopes,complete


def _binding(path):
    path = _safe(path, maximum=8192)
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or set(value) != {'version', 'delivery', 'epoch', 'token'}
            or value['version'] != VERSION or not isinstance(value['delivery'], str)
            or not Path(value['delivery']).is_absolute()
            or not all(isinstance(value[key], str) and HEX.fullmatch(value[key]) for key in ('epoch', 'token'))):
        raise ExecutionStateError()
    return value


def _write_binding(path, value):
    path = Path(path)
    _root(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+'.new')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True, separators=(',', ':'))
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _restricted(request_ref, availability='unavailable', scope=None, attempts=None, reason='state_unavailable'):
    return {'version': VERSION, 'request_ref': request_ref, 'scope': scope or {}, 'availability': availability,
            'read_only': True, 'attempts': attempts or [], 'reason': reason}


def _summarize(context, scanned, complete):
    unresolved = lambda row: row['state'] in UNRESOLVED and row.get('retired') is not True
    rows = sorted(context['attempts'], key=lambda row: not unresolved(row))
    kept, omitted = rows[:MAX_CONTEXT], rows[MAX_CONTEXT:]
    omitted_unresolved = sum(unresolved(row) for row in omitted)
    context['attempts'] = kept
    context['coverage'] = {**scanned, 'complete': complete, 'summary_complete': not omitted,
        'scoped_rows': len(rows), 'returned_rows': len(kept), 'omitted_rows': len(omitted),
        'omitted_unresolved_rows': omitted_unresolved,
        'omitted_resolved_rows': len(omitted)-omitted_unresolved,
        'omitted_completed_rows': sum(row['state']=='completed' for row in omitted)}
    if omitted_unresolved:
        context.update(availability='incomplete',read_only=True,reason='unresolved_summary_limit')
    return context


def bind_registration(delivery_path, action_dir, *, first_use=False):
    """Bind existing history, or bootstrap only a positively marked first Store.

    The delivery marker is committed before ledger creation. An interrupted bind
    therefore fails closed on the next startup instead of blessing empty evidence.
    """
    result = {'version': VERSION, 'availability': 'unavailable', 'read_only': True}
    try:
        delivery = _safe(Path(delivery_path).absolute())
        root = _root(Path(action_dir).absolute())
        ledger, marker = root/'actions.sqlite3', root/BINDING_FILE
        if root.exists():
            for part in (root, *root.parents):
                info = part.stat(follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise ExecutionStateError()
        with closing(sqlite3.connect(delivery.as_uri()+'?mode=rw', uri=True, timeout=0.25)) as store:
            store.row_factory = sqlite3.Row
            deadline = time.monotonic()+MAX_SECONDS
            store.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            with store:
                store.execute('BEGIN IMMEDIATE')
                epoch = _metadata(store, 'execution_epoch')
                if epoch is None:
                    epoch = os.urandom(32).hex()
                    store.execute("INSERT INTO metadata VALUES ('execution_epoch',?)", (epoch,))
                    store.execute("INSERT OR IGNORE INTO metadata VALUES ('execution_origin','legacy')")
                if not isinstance(epoch, str) or not HEX.fullmatch(epoch):raise ExecutionStateError()
                _schema(store)
                rows = store.execute('''SELECT m.key,m.sender,m.conversation FROM messages m
                    LEFT JOIN request_scopes r ON r.source_key=m.key WHERE r.source_key IS NULL LIMIT ?''',
                                     (MAX_SCAN+1,)).fetchall()
                if len(rows) > MAX_SCAN:raise ExecutionStateError()
                for row in rows:remember_scope(store, row['key'], row['sender'], row['conversation'])
                token = _metadata(store, 'execution_binding')
                origin = _metadata(store, 'execution_origin')
                if marker.exists() or _anchor(root).exists() or token is not None:
                    value = _binding(marker)
                    if (value['delivery'] != str(delivery) or value['epoch'] != epoch or value['token'] != token):
                        raise ExecutionStateError()
                    if _binding(_anchor(root)) != value:raise ExecutionStateError()
                    with _read(ledger) as actions:
                        known = dict(actions.execute('SELECT key,value FROM execution_binding'))
                    if known != {key: str(item) for key, item in value.items()}:raise ExecutionStateError()
                    return _registration_status(store, ledger, epoch)
                if not ledger.exists():
                    # An old or interrupted Store cannot turn a lost ledger into
                    # empty history. Persist the required-binding evidence too.
                    if (not first_use or origin != 'fresh'
                            or root.exists() and any(root.iterdir())):
                        token = os.urandom(32).hex()
                        store.execute("INSERT INTO metadata VALUES ('execution_binding',?)", (token,))
                        store.commit()
                        _write_binding(_anchor(root), {'version': VERSION, 'delivery': str(delivery), 'epoch': epoch, 'token': token})
                        return result
                else:
                    _safe(ledger)
                    with _read(ledger) as actions:
                        actions.execute('SELECT request,ordinal,kind,state,receipt FROM actions LIMIT 1').fetchall()
                        actions.execute('SELECT request FROM attempts LIMIT 1').fetchall()
                        if actions.execute("SELECT 1 FROM sqlite_master WHERE name='execution_binding'").fetchone():
                            raise ExecutionStateError()
                token = os.urandom(32).hex()
                value = {'version': VERSION, 'delivery': str(delivery), 'epoch': epoch, 'token': token}
                store.execute("INSERT INTO metadata VALUES ('execution_binding',?)", (token,))
            from .action_state import _database
            with _database(root) as actions:
                with actions:
                    actions.execute('BEGIN IMMEDIATE')
                    actions.execute('CREATE TABLE execution_binding(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                    actions.executemany('INSERT INTO execution_binding VALUES (?,?)',
                                        [(key, str(item)) for key, item in value.items()])
            _write_binding(marker, value)
            _write_binding(_anchor(root), value)
            return _registration_status(store, ledger, epoch)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return result


def _scope(store, request_ref, epoch):
    row = store.execute('SELECT source_key,sender_ref,conversation_ref,profile_epoch,rowid AS ingestion_sequence FROM request_scopes WHERE request_ref=?',
                        (request_ref,)).fetchone()
    if (row is None or not _identity(row['source_key']) or _digest(row['source_key']) != request_ref
            or row['profile_epoch'] != epoch or not all(HEX.fullmatch(row[key] or '') for key in ('sender_ref', 'conversation_ref'))):
        raise ExecutionStateError()
    original = store.execute('SELECT sender,conversation FROM messages WHERE key=?', (row['source_key'],)).fetchone()
    if original is not None and (not all(_identity(item) for item in original)
            or _digest(original['sender']) != row['sender_ref']
            or _digest(original['conversation']) != row['conversation_ref']):
        raise ExecutionStateError()
    return row


def _registration_status(store, ledger, epoch):
    result = {'version': VERSION, 'availability': 'complete', 'read_only': False, 'profile_ref': _digest(epoch)}
    try:
        with _read(ledger) as actions:
            attempts = actions.execute('SELECT request FROM attempts LIMIT ?', (MAX_SCAN+1,)).fetchall()
            rows = actions.execute('SELECT request,kind,state FROM actions LIMIT ?', (MAX_SCAN+1,)).fetchall()
        if len(rows) > MAX_SCAN or len(attempts) > MAX_SCAN:raise ExecutionStateError()
        refs = {row[0] for row in attempts}
        for ref in refs:_scope(store, ref, epoch)
        for ref, kind, state in rows:
            _scope(store, ref, epoch)
            if ref not in refs and (kind, state) != ('native', 'discarded'):raise ExecutionStateError()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        result.update(availability='incomplete',read_only=True)
    return result


def inspect_context(action_dir, request_id, requester_id=None, *, db=None, allow_standalone=False):
    request_ref = _digest(request_id) if _identity(request_id) else ''
    context = _restricted(request_ref)
    if not request_ref:return context
    deadline = time.monotonic()+MAX_SECONDS
    scanned = {'action_rows_scanned': 0, 'attempt_rows_scanned': 0, 'delivery_rows_scanned': 0, 'progress_rows_scanned': 0}
    try:
        root = _root(Path(action_dir).absolute())
        marker, ledger = root/BINDING_FILE, root/'actions.sqlite3'
        delivery_evidence = root.parent/'delivery.sqlite3'
        if not marker.exists():
            registered = (_anchor(root).exists() or delivery_evidence.exists()
                          or Path(str(delivery_evidence)+'-wal').exists() or (root/'delivery.sqlite3').exists())
            if ledger.exists():
                with _read(ledger) as check:
                    registered = registered or bool(check.execute("SELECT 1 FROM sqlite_master WHERE name='execution_binding'").fetchone())
            if not registered and allow_standalone:
                return {'version': VERSION, 'request_ref': request_ref, 'scope': {}, 'availability': 'standalone',
                        'read_only': False, 'attempts': []}
            return context
        binding = _binding(marker)
        if _binding(_anchor(root)) != binding:raise ExecutionStateError()
        with _read(binding['delivery']) as store:
            epoch = _metadata(store, 'execution_epoch')
            if binding['epoch'] != epoch or binding['token'] != _metadata(store, 'execution_binding'):
                return context
            current = store.execute('SELECT key,sender,conversation FROM messages WHERE key=?', (request_id,)).fetchone()
            if current is None or not all(_identity(current[key]) for key in ('sender', 'conversation')):
                return _restricted(request_ref, 'incomplete', reason='current_scope_unavailable')
            current_scope = _scope(store, request_ref, epoch)
            if (current_scope['sender_ref'] != _digest(current['sender'])
                    or current_scope['conversation_ref'] != _digest(current['conversation'])
                    or requester_id is not None and (not _identity(requester_id) or requester_id != current['sender'])):
                return _restricted(request_ref, 'incomplete', reason='requester_scope_mismatch')
            scope = {'sender_ref': current_scope['sender_ref'], 'conversation_ref': current_scope['conversation_ref'],
                     'profile_ref': _digest(epoch)}
            context = {'version': VERSION, 'request_ref': request_ref, 'scope': scope, 'availability': 'complete',
                       'read_only': False, 'attempts': []}
            dependencies,ancestry_complete = related_scopes(store, request_id, epoch, deadline)
            pairs = {(item['sender_ref'], item['conversation_ref']) for item in dependencies}
            context['related_request_refs'] = [_digest(item['source_key']) for item in dependencies[1:]]
            if not ancestry_complete:
                context.update(availability='incomplete',read_only=True,reason='related_context_unavailable')
            def same_scope(ref):
                known = _scope(store, ref, epoch)
                return (known['sender_ref'], known['conversation_ref']) in pairs
            @contextmanager
            def action_connection():
                if db is not None:
                    _safe(ledger)
                    names = [row[2] for row in db.execute('PRAGMA database_list') if row[1]=='main']
                    if len(names)!=1 or Path(names[0]).absolute()!=ledger:raise ExecutionStateError()
                    yield db
                else:
                    with _read(ledger) as connection:yield connection
            with action_connection() as actions:
                known = dict(actions.execute('SELECT key,value FROM execution_binding'))
                if known != {key: str(item) for key, item in binding.items()}:raise ExecutionStateError()
                from .execution_recovery import read_retirements
                retirements = read_retirements(actions, store, binding)
                dependency_refs = [_digest(item['source_key']) for item in dependencies[1:]]
                if request_ref in retirements:
                    return _summarize(_restricted(request_ref, 'complete', scope=scope,
                        reason='retired_request_no_replay'), scanned, ancestry_complete)
                if any(ref in retirements for ref in dependency_refs):
                    return _summarize(_restricted(request_ref, 'complete', scope=scope,
                        reason='retired_task_dependency'), scanned, ancestry_complete)
                context['retired_unknowns'] = []
                rows = actions.execute('SELECT request,ordinal,kind,state,receipt FROM actions ORDER BY request,ordinal LIMIT ?',
                                       (MAX_SCAN+1,)).fetchall()
                attempts = actions.execute('SELECT request FROM attempts ORDER BY request LIMIT ?', (MAX_SCAN+1,)).fetchall()
                scanned.update(action_rows_scanned=len(rows),attempt_rows_scanned=len(attempts))
                if len(rows) > MAX_SCAN or len(attempts) > MAX_SCAN:raise ExecutionStateError()
                attempt_refs = {row[0] for row in attempts}
                for ref in attempt_refs:
                    if time.monotonic() >= deadline:raise ExecutionStateError()
                    if ref != request_ref:same_scope(ref)  # Every legacy reservation needs real Store mapping.
                for row in rows:
                    if time.monotonic() >= deadline:raise ExecutionStateError()
                    ref, ordinal, kind, state, receipt = tuple(row)
                    if ref == request_ref:continue
                    if ref not in attempt_refs and (kind,state)!=('native','discarded'):raise ExecutionStateError()
                    if not same_scope(ref):continue
                    if kind not in ACTION_KINDS or state not in ACTION_STATES or type(ordinal) is not int or ordinal < 1:
                        raise ExecutionStateError()
                    if state in ('not_started','discarded') and kind!='native':raise ExecutionStateError()
                    receipt_ref = None
                    if receipt is not None:
                        from .action_state import (_receipt, public_receipt, ATLASSIAN_RECEIPT,
                                                   JENKINS_RECEIPT, JENKINS_ANNOTATION,
                                                   MAX_NATIVE_RECEIPT_BYTES, MAX_RECEIPT_BYTES)
                        limit=MAX_NATIVE_RECEIPT_BYTES if kind=='native' else MAX_RECEIPT_BYTES
                        if not isinstance(receipt, str) or len(receipt.encode('utf-8')) > limit:raise ExecutionStateError()
                        from .knowledge import Source
                        source=Source(**json.loads(receipt));_receipt(source)
                        receipt_kind=('native' if source.origin=='native' else 'edit' if source.id.startswith('action-edit-')
                                      else 'atlassian' if ATLASSIAN_RECEIPT.fullmatch(source.id)
                                      else 'jenkins' if JENKINS_RECEIPT.fullmatch(source.id)
                                      else 'jenkins_annotation' if JENKINS_ANNOTATION.fullmatch(source.id) else 'check')
                        if receipt_kind!=kind:raise ExecutionStateError()
                        projected=public_receipt(source) if kind in ('jenkins','jenkins_annotation') else source
                        receipt_ref = _digest(_receipt(projected) if projected!=source else receipt)
                    if state == 'completed' and receipt_ref is None:raise ExecutionStateError()
                    context['attempts'].append({'request_ref': ref, 'ordinal': ordinal, 'kind': kind,
                                                'state': state, 'receipt_ref': receipt_ref})
                    retirement = retirements.get(ref)
                    retired = retirement is not None and permits_fresh_request(
                        request_ref, dependency_refs, current_scope['ingestion_sequence'], retirement)
                    if retired:
                        context['attempts'][-1]['retired'] = True
                        context['retired_unknowns'].append({'request_ref': ref, 'outcome': 'unknown',
                            'disposition': 'retired_unknown', 'resume_permitted': False})
                    elif state in ('pending', 'held', 'failed'):
                        context['read_only'] = True
                        if retirement is not None:
                            context['reason'] = 'recovery_requires_fresh_request'
            # Native/work actions and Teams POST uncertainty are independent.
            pending = store.execute("SELECT key,state FROM messages WHERE state IN ('generating','sending','uncertain') LIMIT ?",
                                    (MAX_SCAN+1,)).fetchall()
            progress = store.execute("SELECT message_key,state FROM progress WHERE state IN ('sending','uncertain') LIMIT ?",
                                     (MAX_SCAN+1,)).fetchall()
            scanned.update(delivery_rows_scanned=len(pending),progress_rows_scanned=len(progress))
            if len(pending) > MAX_SCAN or len(progress) > MAX_SCAN:raise ExecutionStateError()
            for kind, rows in (('teams_reply', pending), ('teams_progress', progress)):
                for raw, state in rows:
                    if time.monotonic() >= deadline:raise ExecutionStateError()
                    if not _identity(raw):raise ExecutionStateError()
                    ref = _digest(raw)
                    if ref == request_ref or not same_scope(ref):continue
                    context['attempts'].append({'request_ref': ref, 'ordinal': 0, 'kind': kind,
                                                'state': state, 'receipt_ref': None})
                    context['read_only'] = True
            return _summarize(context,scanned,ancestry_complete)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return _summarize(_restricted(request_ref, 'incomplete' if context['scope'] else 'unavailable', scope=context['scope'],
                           attempts=context['attempts'], reason='incomplete_execution_evidence'),scanned,False)


def require_actions(action_dir, request_id, *, db=None):
    if inspect_context(action_dir, request_id, db=db)['read_only']:
        raise ExecutionStateError()
