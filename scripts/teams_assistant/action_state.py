"""Private durable action attempts: a retried Teams request cannot act twice.

Only the coordinator supplies this directory and the incoming delivery identity.
The ledger keeps bounded receipts and hashes, never code, prompts or credentials.
Pending actions remain held after interruption; they are not evidence of success.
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

from . import org_profile
from .sources import Source, has_symlink
from .privacy import contains_sensitive_material, contains_sensitive_configuration


MAX_ACTIONS = 24
MAX_LEDGER_BYTES = 32 * 1024 * 1024
MAX_RECEIPT_BYTES = 4096
MAX_NATIVE_RECEIPT_BYTES = 16384
CHECK_ENDPOINTS = ('npipe:////./pipe/dockerDesktopLinuxEngine', 'unix:///var/run/docker.sock')
CHECK_NAME = re.compile(r'utopia-check-[0-9a-f]{24}\Z')
ATLASSIAN_OPERATIONS = ('confluence_update', 'confluence_create', 'jira_comment', 'jira_update', 'jira_transition', 'jira_create',
                        'pr_comment', 'pr_approve', 'jira_sprint')
ATLASSIAN_RECEIPT = re.compile(r'action-(?:confluence-update|confluence-create|jira-comment|jira-update|jira-transition|jira-create'
                               r'|pr-comment|pr-approve|jira-sprint)-[0-9a-f]{24}\Z')
ATLASSIAN_URL = re.compile(r'https://[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net/[^\s<>"\x27\\]{0,1500}\Z')
JENKINS_RECEIPT = re.compile(r'action-jenkins-build-[0-9a-f]{24}\Z')


def bitbucket_url():
    """Pull request receipts name one pull request in the owner's Bitbucket workspace (escaped; never matches unset)."""
    return re.compile(r'https://bitbucket\.org/' + org_profile.active().workspace_pattern
                      + r'/[a-z0-9][a-z0-9_.-]{0,62}/pull-requests/[0-9]{1,9}[^\s<>"\x27\\]{0,200}\Z')
JENKINS_ANNOTATION = re.compile(r'action-jenkins-annotation-[0-9a-f]{24}\Z')


class ActionStateError(ValueError):
    """Fixed redacted ledger errors, safe to return through the work broker."""


def _regular(path):
    if has_symlink(path):
        raise ActionStateError('Private action state cannot use linked or nonregular files.')
    if not path.exists():
        return
    info = path.stat(follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or has_symlink(path)
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        raise ActionStateError('Private action state cannot use linked or nonregular files.')


@contextmanager
def _database(private_dir):
    try:
        root = Path(private_dir)
        if not root.is_absolute() or has_symlink(root):
            raise ActionStateError('Private action state must use a safe local directory.')
        root.mkdir(parents=True, exist_ok=True)
        if has_symlink(root) or not root.is_dir():
            raise ActionStateError('Private action state must use a safe local directory.')
        path = root / 'actions.sqlite3'
        for name in (path, Path(str(path) + '-journal'), Path(str(path) + '-wal'), Path(str(path) + '-shm')):
            _regular(name)
        if not path.exists():
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.close(descriptor)
            except FileExistsError:
                _regular(path)
        with closing(sqlite3.connect(path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA synchronous=FULL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS attempts(
                    request TEXT PRIMARY KEY, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS actions(
                    request TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    kind TEXT NOT NULL, state TEXT NOT NULL, metadata TEXT NOT NULL,
                    receipt TEXT, updated REAL NOT NULL,
                    PRIMARY KEY(request,ordinal));
                CREATE INDEX IF NOT EXISTS action_recovery ON actions(kind,state);
                CREATE TABLE IF NOT EXISTS jenkins_resolutions(
                    controller TEXT NOT NULL, queue_id INTEGER NOT NULL,
                    job TEXT NOT NULL, build_number INTEGER NOT NULL, observed REAL NOT NULL,
                    PRIMARY KEY(controller,queue_id));
            ''')
            if 'mode' not in {row[1] for row in db.execute('PRAGMA table_info(attempts)')}:
                db.execute("ALTER TABLE attempts ADD COLUMN mode TEXT NOT NULL DEFAULT 'controlled'")
            if 'reason' not in {row[1] for row in db.execute('PRAGMA table_info(actions)')}:
                db.execute("ALTER TABLE actions ADD COLUMN reason TEXT")  # Why an action was held (fixed code: safe detail).
            yield db
    except ActionStateError:
        raise
    except (OSError, ValueError, TypeError, sqlite3.Error):
        raise ActionStateError('Private action state is unavailable; actions are held.') from None


HOLD_REASON = re.compile(r'[a-z_]{1,40}: [^\x00-\x1f]{1,300}')


def _metadata(kind, value):
    if not isinstance(value, dict):
        raise ActionStateError('Invalid action metadata.')
    if kind == 'check':
        if (set(value) != {'name', 'endpoint'} or not isinstance(value.get('name'), str)
                or not CHECK_NAME.fullmatch(value['name']) or value.get('endpoint') not in CHECK_ENDPOINTS):
            raise ActionStateError('Invalid owned check-container identity.')
    elif kind == 'edit':
        if (set(value) != {'target', 'before', 'after'}
                or any(not isinstance(item, str) or not re.fullmatch(r'[0-9a-f]{64}', item) for item in value.values())):
            raise ActionStateError('Invalid edit receipt metadata.')
    elif kind == 'atlassian':
        if (set(value) != {'operation', 'target'} or value.get('operation') not in ATLASSIAN_OPERATIONS
                or not isinstance(value.get('target'), str) or not re.fullmatch(r'[0-9a-f]{64}', value['target'])):
            raise ActionStateError('Invalid Atlassian write metadata.')
    elif kind == 'native':
        if (set(value) != {'provider', 'run', 'workspace'}
                or value.get('provider') not in ('codex', 'claude')
                or not isinstance(value.get('run'), str) or not re.fullmatch(r'[0-9a-f]{24}', value['run'])
                or not isinstance(value.get('workspace'), str) or not re.fullmatch(r'[0-9a-f]{64}', value['workspace'])):
            raise ActionStateError('Invalid native job metadata.')
    elif kind in ('jenkins', 'jenkins_annotation'):
        if (set(value) != {'target'} or not isinstance(value.get('target'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', value['target'])):
            raise ActionStateError('Invalid Jenkins build metadata.')
    else:
        raise ActionStateError('Unknown local action kind.')
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _receipt(source):
    if not isinstance(source, Source):
        raise ActionStateError('Invalid local action receipt.')
    native = source.origin == 'native' and re.fullmatch(r'native-run-[0-9a-f]{24}', source.id)
    action = source.origin == 'action' and re.fullmatch(r'action-(?:edit|check)-[0-9a-f]{24}', source.id)
    # Remote write receipts name the exact Atlassian object they changed.
    remote = (source.origin == 'action' and isinstance(source.id, str) and ATLASSIAN_RECEIPT.fullmatch(source.id)
              and isinstance(source.url, str)
              and (bitbucket_url() if source.id.startswith('action-pr-') else ATLASSIAN_URL).fullmatch(source.url))
    jenkins = source.origin == 'action' and JENKINS_RECEIPT.fullmatch(source.id)
    if jenkins:
        try:
            from urllib.parse import urlsplit
            value = json.loads(source.text)
            parsed = urlsplit(source.url)
            required = {'kind', 'job', 'queue_id', 'status', 'verified', 'url', 'attribution', 'target', 'cleanup_confirmed'}
            newer = {'definitions_sha256', 'parameters_sha256', 'requester_provenance'}
            opaque = required | newer | {'identity_version'}
            legacy_public = (required - {'target'}) | {'identity_version', 'requester_provenance'}
            if (set(value) not in (required, required | newer, opaque, legacy_public)
                    or set(value) == opaque and value.get('identity_version') != 'opaque_hmac_v1'
                    or set(value) == legacy_public and (value.get('identity_version') != 'legacy_reconciliation'
                                                        or value.get('requester_provenance') != 'pending')
                    or value['kind'] != 'jenkins_build' or value['status'] != 'queued'
                    or value['verified'] != 'queue_accepted' or value['url'] != source.url
                    or type(value['queue_id']) is not int or not 0 < value['queue_id'] < 10**15
                    or type(value['cleanup_confirmed']) is not bool
                    or not isinstance(value['job'], str)
                    or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}(?:/[A-Za-z0-9_.-]{1,100}){0,5}', value['job'])
                    or '..' in value['job'] or not isinstance(value['attribution'], str)
                    or not 1 <= len(value['attribution']) <= 400
                    or 'target' in value and (not isinstance(value['target'], str) or not re.fullmatch(r'[0-9a-f]{64}', value['target']))
                    or parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                    or parsed.port not in (None, 443) or parsed.query or parsed.fragment
                    or not re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*/queue/item/' + str(value['queue_id']) + '/?', parsed.path)
                    or any(part in ('.', '..') for part in parsed.path.split('/'))):
                raise ValueError
            if newer <= set(value) and (value['requester_provenance'] != 'pending'
                    or any(not isinstance(value[key], str) or not re.fullmatch(r'[0-9a-f]{64}', value[key])
                           for key in ('definitions_sha256', 'parameters_sha256'))):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ActionStateError('Invalid Jenkins queue receipt.') from None
    annotation = source.origin == 'action' and JENKINS_ANNOTATION.fullmatch(source.id)
    if annotation:
        try:
            from urllib.parse import urlsplit
            value = json.loads(source.text)
            parsed = urlsplit(source.url)
            required = {'kind', 'job', 'queue_id', 'build_number', 'url', 'verified', 'requester_count',
                        'attribution_sha256', 'before_sha256', 'after_sha256', 'cleanup_confirmed'}
            opaque = required | {'identity_version'}
            legacy_public = (required - {'before_sha256', 'after_sha256'}) | {'identity_version'}
            if (set(value) not in (required, opaque, legacy_public)
                    or set(value) == opaque and value.get('identity_version') != 'opaque_hmac_v1'
                    or set(value) == legacy_public and value.get('identity_version') != 'legacy_reconciliation'
                    or value['kind'] != 'jenkins_annotation' or value['verified'] != 'remote_requester_provenance'
                    or value['url'] != source.url or not isinstance(value['job'], str)
                    or type(value['queue_id']) is not int or not 0 < value['queue_id'] < 10**15
                    or type(value['build_number']) is not int or not 0 < value['build_number'] < 10**15
                    or type(value['requester_count']) is not int or not 1 <= value['requester_count'] <= 128
                    or type(value['cleanup_confirmed']) is not bool
                    or any(not isinstance(value[key], str) or not re.fullmatch(r'[0-9a-f]{64}', value[key])
                           for key in ('attribution_sha256', 'before_sha256', 'after_sha256') if key in value)
                    or parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                    or parsed.port not in (None, 443) or parsed.query or parsed.fragment
                    or not re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*/(?:job/[A-Za-z0-9_.-]+/){1,6}'
                                        + str(value['build_number']) + '/', parsed.path)
                    or any(part in ('.', '..') for part in parsed.path.split('/'))):
                raise ValueError
            suffix = ''.join('/job/' + part for part in value['job'].split('/')) + '/' + str(value['build_number']) + '/'
            if not source.url.endswith(suffix):
                raise ValueError
            _jenkins_binding(source.url[:-len(suffix)], value['job'], value['queue_id'], value['build_number'])
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ActionStateError('Invalid verified Jenkins requester annotation.') from None
    if not remote and not jenkins and not annotation and (source.url or not (native or action)):
        raise ActionStateError('Invalid local action receipt.')
    value = {name: getattr(source, name) for name in ('id', 'title', 'text', 'url', 'origin')}
    if (not isinstance(source.title, str) or not isinstance(source.text, str)
            or contains_sensitive_material(source.title + '\n' + source.text)
            or contains_sensitive_configuration(source.title + '\n' + source.text)):
        raise ActionStateError('Sensitive text cannot enter action metadata.')
    wire = json.dumps(value, ensure_ascii=True, separators=(',', ':'))
    if len(wire.encode()) > (MAX_NATIVE_RECEIPT_BYTES if native else MAX_RECEIPT_BYTES):
        raise ActionStateError('The action receipt exceeded its metadata limit.')
    return wire


def public_receipt(source):
    """Hide obsolete Jenkins comparison oracles without changing private rows."""
    build = bool(JENKINS_RECEIPT.fullmatch(source.id))
    annotation = bool(JENKINS_ANNOTATION.fullmatch(source.id))
    if source.origin != 'action' or not (build or annotation):
        return source
    value = json.loads(source.text)
    if value.get('identity_version') in ('opaque_hmac_v1', 'legacy_reconciliation'):
        return source
    private_fields = ('target', 'definitions_sha256', 'parameters_sha256') if build else ('before_sha256', 'after_sha256')
    value = {key: item for key, item in value.items() if key not in private_fields}
    value.update(identity_version='legacy_reconciliation')
    if build:
        value['requester_provenance'] = 'pending'
    # These are public queue facts, independent of any protected default or old
    # source ID. The private original remains available for reconciliation.
    scope = json.dumps([source.url, value['job'], value['queue_id']], sort_keys=True).encode()
    identity = ('action-jenkins-build-' if build else 'action-jenkins-annotation-') + hashlib.sha256(scope).hexdigest()[:24]
    return Source(identity, source.title, json.dumps(value, sort_keys=True), source.url, source.origin)


def private_identity_key(private_dir, *, create=False):
    """Reuse registered binding, or one stable standalone key in this ledger.

    The parent may create a standalone key only after current action admission.
    Readback never creates a key; partial/corrupt registered evidence never falls
    back to a new identity. No key or unkeyed protected digest is returned to AI.
    """
    from . import execution_state as execution
    root = Path(private_dir)
    path = root / 'actions.sqlite3'
    def inspect(db):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        marker, anchor = root / execution.BINDING_FILE, execution._anchor(root)
        delivery = root.parent / 'delivery.sqlite3'
        if marker.exists() or anchor.exists() or delivery.exists() or 'execution_binding' in tables:
            binding = execution._binding(marker)
            if (execution._binding(anchor) != binding or Path(binding['delivery']).absolute() != delivery
                    or 'execution_binding' not in tables
                    or dict(db.execute('SELECT key,value FROM execution_binding')) != {key: str(value) for key, value in binding.items()}):
                raise ActionStateError('The private registered identity binding is unavailable.')
            with execution._read(delivery) as store:
                if (execution._metadata(store, 'execution_binding') != binding['token']
                        or execution._metadata(store, 'execution_epoch') != binding['epoch']):
                    raise ActionStateError('The private registered identity binding is unavailable.')
            return bytes.fromhex(binding['token'])
        if 'private_identity_keys' not in tables:
            if db.execute("SELECT 1 FROM actions WHERE kind='jenkins' LIMIT 1").fetchone():
                raise ActionStateError('An earlier Jenkins identity requires reconciliation before key creation.')
            return None
        row = db.execute('SELECT key FROM private_identity_keys WHERE purpose=?', ('jenkins-v1',)).fetchone()
        if row is None or not isinstance(row[0], bytes) or len(row[0]) != 32:
            raise ActionStateError('The private action identity key is unavailable; reconciliation is required.')
        return row[0]
    try:
        if type(create) is not bool or not root.is_absolute() or has_symlink(root) or not path.is_file():
            raise ActionStateError('Private action identity requires an existing owned ledger.')
        _regular(path)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            key = inspect(db)
        if key is not None or not create:
            return key
        with _database(root) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                key = inspect(db)
                if key is None:
                    key = os.urandom(32)
                    db.execute('CREATE TABLE private_identity_keys(purpose TEXT PRIMARY KEY,key BLOB NOT NULL)')
                    db.execute('INSERT INTO private_identity_keys VALUES (?,?)', ('jenkins-v1', key))
        return key
    except (OSError, ValueError, TypeError, sqlite3.Error):
        raise ActionStateError('Private action identity is unavailable; reconciliation is required.') from None


def _admit(db, headroom):
    # Admission only. Existing receipts and owned-container cleanup must remain
    # available even when earlier retained state has crossed the budget.
    size = db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
    if size + headroom > MAX_LEDGER_BYTES:
        raise ActionStateError('Private action state reached its retained-identity limit; new actions are held.')


class ActionSession:
    """Reserve exactly one execution attempt for one trusted message identity."""
    def __init__(self, private_dir, request_id, *, mode='controlled'):
        if mode not in ('controlled', 'native'):
            raise ActionStateError('Invalid local action attempt mode.')
        if (not isinstance(request_id, str) or not request_id or len(request_id) > 512
                or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in request_id)):
            raise ActionStateError('A trusted incoming action identity is required.')
        self.private_dir = Path(private_dir)
        self.mode = mode
        self.request_id = request_id  # Trusted raw Store key stays inside the coordinator.
        self.request = hashlib.sha256(request_id.encode('utf-8')).hexdigest()
        self._execution_barrier()
        with _database(self.private_dir) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                self._execution_barrier(db)
                if db.execute('SELECT 1 FROM attempts WHERE request=?', (self.request,)).fetchone():
                    self.active = False
                else:
                    _admit(db, MAX_NATIVE_RECEIPT_BYTES + MAX_ACTIONS * (MAX_RECEIPT_BYTES + 2048))
                    db.execute('INSERT INTO attempts(request,created,mode) VALUES (?,?,?)', (self.request, time.time(), mode))
                    self.active = True

    def _execution_barrier(self, db=None):
        from .execution_state import inspect_context, ERROR
        # Raw host API sessions may be unbound only without any registration or
        # delivery evidence. A registered worker always takes the strict path.
        context = inspect_context(self.private_dir, self.request_id, db=db, allow_standalone=True)
        if context['read_only']:raise ActionStateError(ERROR)

    @property
    def receipts(self):
        with _database(self.private_dir) as db:
            rows = db.execute("SELECT receipt FROM actions WHERE request=? AND state='completed' ORDER BY ordinal LIMIT ?",
                              (self.request, MAX_ACTIONS)).fetchall()
        result = []
        for row in rows:
            try:
                value = json.loads(row['receipt'])
                source = Source(**value)
                _receipt(source)
            except (ValueError, TypeError):
                raise ActionStateError('Retained action evidence is invalid; actions are held.') from None
            result.append(public_receipt(source))
        return result

    def status(self):
        with _database(self.private_dir) as db:
            states = dict(db.execute('SELECT state,COUNT(*) FROM actions WHERE request=? GROUP BY state', (self.request,)))
        return {'active': self.active, 'attempt_reserved': True,
                'completed': states.get('completed', 0), 'pending': states.get('pending', 0),
                'held': states.get('held', 0) + states.get('not_started', 0), 'failed': states.get('failed', 0),
                'retry_actions_permitted': False}

    def begin(self, kind, metadata):
        if not self.active:
            raise ActionStateError('This message already attempted local actions; automatic replay is held.')
        wire = _metadata(kind, metadata)
        with _database(self.private_dir) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                self._execution_barrier(db)
                _admit(db, (MAX_NATIVE_RECEIPT_BYTES if kind == 'native' else MAX_RECEIPT_BYTES) + 2048)
                count = db.execute('SELECT COUNT(*) FROM actions WHERE request=?', (self.request,)).fetchone()[0]
                if count >= MAX_ACTIONS:
                    raise ActionStateError('This message reached its local action limit.')
                db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,updated) VALUES (?,?,?,\'pending\',?,?)',
                           (self.request, count + 1, kind, wire, time.time()))
        return count + 1

    def complete(self, ordinal, source):
        try:
            wire = _receipt(source)
            kind = ('native' if source.origin == 'native' else 'edit' if source.id.startswith('action-edit-')
                    else 'atlassian' if ATLASSIAN_RECEIPT.fullmatch(source.id)
                    else 'jenkins' if JENKINS_RECEIPT.fullmatch(source.id)
                    else 'jenkins_annotation' if JENKINS_ANNOTATION.fullmatch(source.id) else 'check')
            with _database(self.private_dir) as db:
                with db:
                    cursor = db.execute("UPDATE actions SET state='completed',receipt=?,updated=? WHERE request=? AND ordinal=? AND kind=? AND state='pending'",
                                        (wire, time.time(), self.request, ordinal, kind))
                    if cursor.rowcount != 1:
                        raise ActionStateError('The action completion identity is unavailable; actions are held.')
        except ActionStateError:
            self.active = False
            raise

    def hold(self, ordinal, *, cleanup_confirmed=False, reason=None, not_started=False):
        self.active = False
        if reason is not None and (not isinstance(reason, str) or not HOLD_REASON.fullmatch(reason)):
            reason = 'internal_error: hold reason was not recordable'
        with _database(self.private_dir) as db:
            with db:
                db.execute("UPDATE actions SET state=?,updated=?,reason=? WHERE request=? AND ordinal=? AND state='pending'",
                           ('not_started' if not_started else 'failed' if cleanup_confirmed else 'held',
                            time.time(), reason, self.request, ordinal))


def retained_attempt(private_dir, request_id, *, native_only=False):
    """Read attempt existence and completions without creating or reserving state."""
    if (not isinstance(request_id, str) or not request_id or len(request_id) > 512
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in request_id)):
        raise ActionStateError('A trusted incoming action identity is required.')
    root = Path(private_dir)
    if not root.is_absolute() or has_symlink(root):
        raise ActionStateError('Private action state must use a safe local directory.')
    path = root / 'actions.sqlite3'
    if not path.exists():
        return False, []
    _regular(path)
    request = hashlib.sha256(request_id.encode('utf-8')).hexdigest()
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            attempted = db.execute('SELECT 1 FROM attempts WHERE request=?', (request,)).fetchone() is not None
            if native_only and attempted:
                columns = {row[1] for row in db.execute('PRAGMA table_info(attempts)')}
                native_mode = 'mode' in columns and db.execute("SELECT 1 FROM attempts WHERE request=? AND mode='native'", (request,)).fetchone() is not None
                native_action = db.execute("SELECT 1 FROM actions WHERE request=? AND kind='native'", (request,)).fetchone() is not None
                attempted = native_mode or native_action
            rows = db.execute("SELECT receipt FROM actions WHERE request=? AND state='completed' ORDER BY ordinal LIMIT ?",
                              (request, MAX_ACTIONS)).fetchall()
        result = []
        for row in rows:
            source = Source(**json.loads(row[0]))
            _receipt(source)
            result.append(public_receipt(source))
        return attempted, result
    except (sqlite3.Error, ValueError, TypeError, OSError):
        raise ActionStateError('Retained action evidence is unavailable.') from None


def discard_native_completion(private_dir, request_id):
    """Forget a retained native completion so the message runs fresh ONCE; True when discarded.

    Allowed only when the request recorded no owner action: every action row is the native job itself
    (no edit/check/Atlassian action, nothing pending), the retained completion delivered nothing (no broker
    receipts), and no earlier discard exists (the 'discarded' row is the once-only marker).
    """
    root = Path(private_dir)
    if (not isinstance(request_id, str) or not request_id or not root.is_absolute() or has_symlink(root)
            or not (root / 'actions.sqlite3').exists()):
        return False
    request = hashlib.sha256(request_id.encode('utf-8')).hexdigest()
    with _database(root) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('SELECT ordinal,kind,state,receipt FROM actions WHERE request=?', (request,)).fetchall()
            if not rows or any(row['kind'] != 'native' or row['state'] != 'completed' for row in rows):
                return False
            for row in rows:
                if row['state'] != 'completed':
                    continue
                try:
                    metadata = json.loads(json.loads(row['receipt'])['text']).get('metadata', {})
                except (ValueError, TypeError, KeyError, AttributeError):
                    return False
                if metadata.get('deliveries') or metadata.get('delivery_refusals'):
                    return False  # Something was, or may have been, delivered as the owner: keep the hold.
                audit = metadata.get('audit')
                invoked = audit.get('invoked_tools') if isinstance(audit, dict) else None
                # Successful tool counts omit failed/uncertain writes. Old receipts without the
                # full invocation audit cannot establish that repeating the request is safe.
                if (not isinstance(invoked, list) or not all(isinstance(tool, str) for tool in invoked)
                        or audit.get('complete') is not True):
                    return False
                from .native_agent import write_capable
                if write_capable(invoked):
                    return False
            db.execute("UPDATE actions SET state='discarded',updated=?,reason=? WHERE request=? AND state IN ('completed','held','failed')",
                       (time.time(), 'discarded: retained result re-run once on the current build', request))
            db.execute('DELETE FROM attempts WHERE request=?', (request,))
    return True


def release_native_startup(private_dir, request_id):
    """Release only a trusted native reservation explicitly stopped before CLI execution.

    Unlike completed-result reruns, no work happened, so repeated connection/startup failures
    may recover without consuming the one permitted no-action completion rerun.
    """
    root = Path(private_dir)
    if (not isinstance(request_id, str) or not request_id or not root.is_absolute() or has_symlink(root)
            or not (root / 'actions.sqlite3').exists()):
        return False
    request = hashlib.sha256(request_id.encode('utf-8')).hexdigest()
    with _database(root) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('SELECT kind,state FROM actions WHERE request=?', (request,)).fetchall()
            if not rows or any(row['kind'] != 'native' or row['state'] != 'not_started' for row in rows):
                return False
            db.execute('DELETE FROM actions WHERE request=?', (request,))
            db.execute('DELETE FROM attempts WHERE request=?', (request,))
    return True


def held_reason(private_dir, request_id):
    """The recorded reason the latest held action of this request stopped, or None (read-only)."""
    root = Path(private_dir)
    path = root / 'actions.sqlite3'
    if (not isinstance(request_id, str) or not request_id or not root.is_absolute() or has_symlink(root) or not path.exists()):
        return None
    try:
        _regular(path)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            if 'reason' not in {row[1] for row in db.execute('PRAGMA table_info(actions)')}:
                return None
            row = db.execute("SELECT reason FROM actions WHERE request=? AND state IN ('held','not_started') AND reason IS NOT NULL ORDER BY ordinal DESC LIMIT 1",
                             (hashlib.sha256(request_id.encode('utf-8')).hexdigest(),)).fetchone()
        return row[0] if row and isinstance(row[0], str) and HOLD_REASON.fullmatch(row[0]) else None
    except (sqlite3.Error, ValueError, OSError):
        return None


def completed_receipts(private_dir, request_id):
    """Inspect prior completion without creating state or reserving an attempt."""
    return retained_attempt(private_dir, request_id)[1]


def _jenkins_binding(controller, job, queue_id, build_number=None):
    """Validate observed identities without granting permission for a service call."""
    from urllib.parse import urlsplit
    from .native_guard import validate_delivery
    try:
        parsed = urlsplit(controller)
        if (not isinstance(controller, str) or parsed.scheme != 'https' or not parsed.hostname
                or parsed.username or parsed.password or parsed.port not in (None, 443) or parsed.query or parsed.fragment
                or not re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*', parsed.path)
                or any(part in ('.', '..') for part in parsed.path.split('/'))
                or type(queue_id) is not int or not 0 < queue_id < 10**15
                or build_number is not None and (type(build_number) is not int or not 0 < build_number < 10**15)
                or contains_sensitive_material(controller + str(job))):
            raise ValueError
        validate_delivery({'kind': 'jenkins_build', 'job': job, 'params': {}}, {})
    except (ValueError, TypeError, AttributeError):
        raise ActionStateError('Invalid observed Jenkins queue/build identity.') from None
    return hashlib.sha256(controller.encode()).hexdigest()


def record_jenkins_resolution(private_dir, controller, job, queue_id, build_number):
    """Append an immutable observed queue/build binding; never change a receipt or trigger a build."""
    identity = _jenkins_binding(controller, job, queue_id, build_number)
    if build_number is None:
        raise ActionStateError('A verified Jenkins build number is required.')
    with _database(private_dir) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT job,build_number FROM jenkins_resolutions WHERE controller=? AND queue_id=?',
                                  (identity, queue_id)).fetchone()
            if existing is not None:
                if existing['job'] != job or existing['build_number'] != build_number:
                    raise ActionStateError('The observed Jenkins queue/build binding changed; investigation is held.')
                return
            _admit(db, 2048)
            db.execute('INSERT INTO jenkins_resolutions(controller,queue_id,job,build_number,observed) VALUES (?,?,?,?,?)',
                       (identity, queue_id, job, build_number, time.time()))


def jenkins_resolution(private_dir, controller, job, queue_id):
    """Read an observed binding after restart/queue expiry; fresh build readback remains required."""
    identity = _jenkins_binding(controller, job, queue_id)
    root = Path(private_dir)
    path = root / 'actions.sqlite3'
    if not root.is_absolute() or has_symlink(root):
        raise ActionStateError('Private action state must use a safe local directory.')
    if not path.exists():
        return None
    _regular(path)
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jenkins_resolutions'").fetchone() is None:
                return None
            row = db.execute('SELECT job,build_number FROM jenkins_resolutions WHERE controller=? AND queue_id=?',
                             (identity, queue_id)).fetchone()
        if row is None:
            return None
        if row[0] != job:
            raise ActionStateError('The observed Jenkins queue belongs to a different job.')
        _jenkins_binding(controller, job, queue_id, row[1])
        return row[1]
    except (sqlite3.Error, ValueError, TypeError, OSError):
        raise ActionStateError('Observed Jenkins build evidence is unavailable.') from None


def jenkins_queued_receipts(private_dir, controller, job, queue_id):
    """Original trusted requester lines for exactly a ledger-owned queue item."""
    _jenkins_binding(controller, job, queue_id)
    url = controller + '/queue/item/' + str(queue_id) + '/'
    needle = '"url":' + json.dumps(url, ensure_ascii=True)
    with _database(private_dir) as db:
        rows = db.execute("SELECT receipt FROM actions WHERE kind='jenkins' AND state='completed' AND instr(receipt,?)>0 LIMIT 129",
                          (needle,)).fetchall()
    if len(rows) > 128:
        raise ActionStateError('Jenkins requester history exceeded its bounded scope.')
    result = []
    for row in rows:
        try:
            source = Source(**json.loads(row['receipt']))
            _receipt(source)
            value = json.loads(source.text)
            if source.url != url or value['job'] != job or value['queue_id'] != queue_id:
                raise ValueError
            result.append(public_receipt(source))
        except (ValueError, KeyError, TypeError):
            raise ActionStateError('Jenkins requester evidence does not match the exact queue item.') from None
    return result

def unfinished_checks(private_dir):
    """Return only exact names previously committed by this trusted ledger."""
    with _database(private_dir) as db:
        rows = db.execute("SELECT request,ordinal,metadata FROM actions WHERE kind='check' AND state IN ('pending','held') ORDER BY updated LIMIT 64").fetchall()
    result = []
    for row in rows:
        try:
            value = json.loads(row['metadata'])
            _metadata('check', value)
        except (ValueError, TypeError):
            raise ActionStateError('Owned check recovery metadata is invalid.') from None
        result.append({'request': row['request'], 'ordinal': row['ordinal'], **value})
    return result


def finish_check_recovery(private_dir, request, ordinal):
    with _database(private_dir) as db:
        with db:
            db.execute("UPDATE actions SET state='failed',updated=? WHERE request=? AND ordinal=? AND kind='check' AND state IN ('pending','held')",
                       (time.time(), request, ordinal))


def pending_check_count(private_dir):
    with _database(private_dir) as db:
        return db.execute("SELECT COUNT(*) FROM actions WHERE kind='check' AND state IN ('pending','held')").fetchone()[0]
