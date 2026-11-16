"""Private tamper-evident native-run audit plus durable run budgets and delivery caps.

Callers pass pre-redacted metadata only: digests of questions and conversations,
sender ids, provider, isolation mode, redacted arguments, counts, delivery receipts,
integrity results, return codes and durations. The audit refuses credential-shaped
values and raw-text fields, caps strings and chains every record by SHA-256 so an
edit, deletion, reorder or truncation is visible to verify(). The chain is unkeyed:
it proves ordering and integrity against partial tampering, not against a writer
able to rewrite the whole suffix and head together.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from .knowledge import _has_symlink
from .privacy import contains_sensitive_material


AUDIT_NAME = 'native-audit.jsonl'
HEAD_NAME = 'native-audit.head'
LOCK_NAME = 'native-audit.lock'
BUDGET_NAME = 'native-budget.sqlite3'
GENESIS = '0' * 64
MAX_AUDIT_BYTES = 4 * 1024 * 1024
AUDIT_BACKUPS = 4
MAX_RECORD_BYTES = 16384
MAX_STRING_CHARS = 500
MAX_ITEMS = 64
MAX_DEPTH = 4
LOCK_SECONDS = 10
RESERVED_FIELDS = frozenset({'seq', 'at', 'prev_sha256', 'sha256'})
# Raw conversation text never enters the audit; callers store text_digest() instead.
RAW_TEXT_FIELDS = frozenset({'question', 'message', 'messages', 'text', 'body', 'prompt', 'reply',
                             'conversation', 'content', 'transcript', 'comment', 'output', 'stdout', 'stderr'})
_FIELD = re.compile(r'[a-z_][a-z0-9_]{0,63}\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')

BUDGET_DEFAULTS = {'native_runs_per_sender_hour': 20, 'native_runs_per_sender_day': 100,
                   'native_runs_per_day': 300, 'native_queue_depth': 5}
BUDGET_MAXIMA = {'native_runs_per_sender_hour': 20, 'native_runs_per_sender_day': 100,
                 'native_runs_per_day': 500, 'native_queue_depth': 20}
DELIVERY_CAP_DEFAULTS = {'git_push': 1, 'pr_create': 1, 'pr_merge': 1, 'jira_comment': 3, 'jenkins_build': 2}
DELIVERY_CAP_MAXIMA = {'git_push': 3, 'pr_create': 3, 'pr_merge': 1, 'jira_comment': 10, 'jenkins_build': 5}
HOUR, DAY = 3600, 86400
# An unreleased reservation older than the run timeout plus margin is abandoned:
# it stops occupying the queue but still counts toward the run windows.
STALE_RESERVATION_SECONDS = 1800
QUEUE_RETRY_SECONDS = 60
BUDGET_RETENTION_SECONDS = 2 * DAY
REASONS = {
    'allowed': 'Native run reserved.',
    'sender_hour': 'This sender reached the hourly native run limit.',
    'sender_day': 'This sender reached the daily native run limit.',
    'global_day': 'The assistant reached its daily native run limit.',
    'queue': 'The native run queue is full.',
    'sender': 'A trusted sender identity is required.',
    'unavailable': 'Native run budget state is unavailable; native work is held.',
}


class NativeAuditError(ValueError):
    """Fixed redacted audit errors; never carries record values."""


def text_digest(text):
    """Digest stored in place of raw question or conversation text."""
    if not isinstance(text, str):
        raise NativeAuditError('Only text can be digested for the native audit.')
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def _record_digest(record):
    return hashlib.sha256(_canonical({key: value for key, value in record.items() if key != 'sha256'}).encode('ascii')).hexdigest()


def _regular(path):
    if _has_symlink(path):
        raise NativeAuditError('Native audit state cannot use linked or nonregular files.')
    if not path.exists():
        return
    info = path.stat(follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        raise NativeAuditError('Native audit state cannot use linked or nonregular files.')


def _private_root(private_dir):
    root = Path(private_dir)
    if not root.is_absolute() or _has_symlink(root):
        raise NativeAuditError('Native audit state must use a safe local directory.')
    root.mkdir(parents=True, exist_ok=True)
    if _has_symlink(root) or not root.is_dir():
        raise NativeAuditError('Native audit state must use a safe local directory.')
    return root


@contextmanager
def _exclusive(path, timeout=LOCK_SECONDS):
    """Blocking cross-process lock with a deadline; the lock file holds no data."""
    _regular(path)
    handle = path.open('a+b')
    try:
        handle.seek(0)
        if path.stat().st_size == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise NativeAuditError('The native audit is busy; native work is held.') from None
                time.sleep(0.01)
        try:
            yield
        finally:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


def _clean(value, depth=0):
    """Validate shape, refuse credential material and cap strings."""
    if depth > MAX_DEPTH:
        raise NativeAuditError('Native audit records cannot nest that deeply.')
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise NativeAuditError('Native audit numbers must be finite.')
        return value
    if isinstance(value, str):
        if contains_sensitive_material(value):
            raise NativeAuditError('Sensitive material cannot enter the native audit.')
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise NativeAuditError('Native audit text must be valid Unicode.')
        return value[:MAX_STRING_CHARS]
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_ITEMS:
            raise NativeAuditError('Native audit lists exceeded their item limit.')
        return [_clean(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > MAX_ITEMS:
            raise NativeAuditError('Native audit objects exceeded their field limit.')
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or not _FIELD.fullmatch(key):
                raise NativeAuditError('Native audit field names must be short lowercase identifiers.')
            if key in RAW_TEXT_FIELDS:
                raise NativeAuditError('Raw conversation text cannot enter the native audit; store a digest.')
            if isinstance(item, str) and contains_sensitive_material(_canonical({key: item})):
                raise NativeAuditError('Sensitive material cannot enter the native audit.')
            result[key] = _clean(item, depth + 1)
        return result
    raise NativeAuditError('Native audit values must be JSON scalars, lists or objects.')


def _parse(line):
    """Return a verified record from one complete line, or None when it is damaged."""
    if not line.endswith(b'\n'):
        return None
    try:
        record = json.loads(line[:-1].decode('ascii'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if (not isinstance(record, dict) or not RESERVED_FIELDS <= set(record)
            or type(record['seq']) is not int or record['seq'] < 1
            or not isinstance(record['prev_sha256'], str) or not _DIGEST.fullmatch(record['prev_sha256'])
            or not isinstance(record['sha256'], str) or not _DIGEST.fullmatch(record['sha256'])):
        return None
    try:
        if (_canonical(record) + '\n').encode('ascii') != line or _record_digest(record) != record['sha256']:
            return None
    except ValueError:
        return None
    return record


class NativeAudit:
    """Append-only hash-chained JSONL with bounded rotation and a head-hash anchor."""
    def __init__(self, private_dir, clock=time.time, *, max_bytes=MAX_AUDIT_BYTES, backups=AUDIT_BACKUPS):
        if type(max_bytes) is not int or max_bytes < MAX_RECORD_BYTES or type(backups) is not int or not 1 <= backups <= 64:
            raise NativeAuditError('Invalid native audit retention bounds.')
        self.root = _private_root(private_dir)
        self.clock, self.max_bytes, self.backups = clock, max_bytes, backups
        self.path, self.head_path, self.lock_path = self.root / AUDIT_NAME, self.root / HEAD_NAME, self.root / LOCK_NAME

    def _segment(self, index):
        return self.path if index == 0 else self.root / f'native-audit.{index}.jsonl'

    def _segments(self):
        """Oldest to newest; a missing middle backup surfaces as a chain gap."""
        indexes = [index for index in range(self.backups, 0, -1) if self._segment(index).exists()]
        return [self._segment(index) for index in indexes] + [self.path]

    def _head(self):
        _regular(self.head_path)
        if not self.head_path.exists():
            return {'version': 1, 'seq': 0, 'sha256': GENESIS, 'anchor_seq': 0, 'anchor_sha256': GENESIS}
        try:
            head = json.loads(self.head_path.read_bytes().decode('ascii'))
        except (OSError, UnicodeDecodeError, ValueError):
            raise NativeAuditError('The native audit head is damaged; native work is held.') from None
        if (not isinstance(head, dict) or set(head) != {'version', 'seq', 'sha256', 'anchor_seq', 'anchor_sha256'}
                or head['version'] != 1 or any(type(head[key]) is not int or head[key] < 0 for key in ('seq', 'anchor_seq'))
                or any(not isinstance(head[key], str) or not _DIGEST.fullmatch(head[key]) for key in ('sha256', 'anchor_sha256'))
                or head['anchor_seq'] > head['seq']):
            raise NativeAuditError('The native audit head is damaged; native work is held.')
        return head

    def _write_head(self, head):
        temporary = self.root / f'{HEAD_NAME}.{secrets.token_hex(8)}.tmp'
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            with os.fdopen(descriptor, 'wb') as handle:
                handle.write(_canonical(head).encode('ascii'))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.head_path)
        finally:
            if temporary.exists():
                temporary.unlink()
        self._sync_directory()

    def _sync_directory(self):
        if os.name != 'nt':
            descriptor = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def _last(self, path):
        """The final complete record of one segment, or None when it is empty."""
        _regular(path)
        if not path.exists() or path.stat().st_size == 0:
            return None
        with path.open('rb') as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - MAX_RECORD_BYTES - 2))
            data = handle.read()
        record = _parse(data[:-1].rsplit(b'\n', 1)[-1] + b'\n') if data.endswith(b'\n') else None
        if record is None:
            raise NativeAuditError('The native audit log is damaged; native work is held.')
        return record

    def _tip(self, head):
        last = self._last(self.path)
        if last is None:
            return head['seq'], head['sha256']
        # The head trails the log by at most the one record a crash interrupted.
        if not (head['seq'] == last['seq'] and head['sha256'] == last['sha256']
                or head['seq'] == last['seq'] - 1 and head['sha256'] == last['prev_sha256']):
            raise NativeAuditError('The native audit log is damaged; native work is held.')
        return last['seq'], last['sha256']

    def _rotate(self, head, tip):
        head = {**head, 'seq': tip[0], 'sha256': tip[1]}
        self._write_head(head)
        oldest = self._segment(self.backups)
        if oldest.exists():
            dropped = self._last(oldest)
            if dropped is not None:
                head = {**head, 'anchor_seq': dropped['seq'], 'anchor_sha256': dropped['sha256']}
                self._write_head(head)
            oldest.unlink()
        for index in range(self.backups - 1, -1, -1):
            if self._segment(index).exists():
                _regular(self._segment(index))
                os.replace(self._segment(index), self._segment(index + 1))
        self._sync_directory()
        return head

    def append(self, record):
        if not isinstance(record, dict):
            raise NativeAuditError('Native audit records must be objects.')
        if RESERVED_FIELDS & set(record):
            raise NativeAuditError('Native audit chain fields are assigned by the audit.')
        clean = _clean(record)
        at = self.clock()
        if type(at) not in (int, float) or not math.isfinite(at):
            raise NativeAuditError('The native audit clock is invalid.')
        try:
            with _exclusive(self.lock_path):
                head = self._head()
                tip = self._tip(head)
                entry = {**clean, 'seq': tip[0] + 1, 'at': round(float(at), 3), 'prev_sha256': tip[1]}
                entry['sha256'] = _record_digest(entry)
                line = (_canonical(entry) + '\n').encode('ascii')
                if len(line) > MAX_RECORD_BYTES:
                    raise NativeAuditError('The native audit record exceeded its size limit.')
                _regular(self.path)
                if self.path.exists() and self.path.stat().st_size + len(line) > self.max_bytes:
                    head = self._rotate(head, tip)
                descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_BINARY', 0)
                                     | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                try:
                    if os.write(descriptor, line) != len(line):
                        raise NativeAuditError('The native audit write was incomplete; native work is held.')
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                self._write_head({**head, 'seq': entry['seq'], 'sha256': entry['sha256']})
        except NativeAuditError:
            raise
        except (OSError, ValueError, TypeError):
            raise NativeAuditError('The native audit is unavailable; native work is held.') from None
        return entry

    def verify(self):
        try:
            with _exclusive(self.lock_path):
                return self._verify()
        except NativeAuditError:
            return {'ok': False, 'records': 0, 'first_bad': None}
        except (OSError, ValueError, TypeError):
            return {'ok': False, 'records': 0, 'first_bad': None}

    def _verify(self):
        head = self._head()
        count, previous, head_seen = 0, None, head['seq'] == 0 and head['sha256'] == GENESIS
        anchor_pending = False
        for path in self._segments():
            _regular(path)
            if not path.exists():
                continue
            with path.open('rb') as handle:
                for line in handle:
                    expected = head['anchor_seq'] + 1 if previous is None else previous['seq'] + 1
                    record = _parse(line)
                    if record is None:
                        return {'ok': False, 'records': count, 'first_bad': expected}
                    if previous is None:
                        # A crash between anchoring and deleting the oldest segment leaves
                        # the anchor inside the retained chain; it must then match there.
                        anchor_pending = record['seq'] <= head['anchor_seq']
                        if not anchor_pending and (record['seq'] != expected or record['prev_sha256'] != head['anchor_sha256']):
                            return {'ok': False, 'records': count, 'first_bad': expected}
                        if record['seq'] == 1 and record['prev_sha256'] != GENESIS:
                            return {'ok': False, 'records': count, 'first_bad': 1}
                    elif record['seq'] != expected or record['prev_sha256'] != previous['sha256']:
                        return {'ok': False, 'records': count, 'first_bad': expected}
                    if anchor_pending and record['seq'] == head['anchor_seq']:
                        if record['sha256'] != head['anchor_sha256']:
                            return {'ok': False, 'records': count, 'first_bad': record['seq']}
                        anchor_pending = False
                    if record['seq'] == head['seq']:
                        if record['sha256'] != head['sha256']:
                            return {'ok': False, 'records': count, 'first_bad': record['seq']}
                        head_seen = True
                    previous, count = record, count + 1
        tip = previous['seq'] if previous else head['anchor_seq']
        if anchor_pending or not head_seen or tip not in (head['seq'], head['seq'] + 1):
            return {'ok': False, 'records': count, 'first_bad': tip + 1}
        return {'ok': True, 'records': count, 'first_bad': None}


def _bounded(preferences, key, defaults, maxima):
    value = preferences.get(key, defaults[key]) if isinstance(preferences, dict) else defaults[key]
    if type(value) is not int or value < 0:
        return defaults[key]
    return min(value, maxima[key])


def budget_limits(preferences):
    """Effective native run budgets: invalid values use defaults, large ones clamp."""
    return {key: _bounded(preferences, key, BUDGET_DEFAULTS, BUDGET_MAXIMA) for key in BUDGET_DEFAULTS}


def delivery_caps(preferences):
    """Per-run delivery caps from preferences['native_delivery_caps'] within hard maxima."""
    overrides = preferences.get('native_delivery_caps') if isinstance(preferences, dict) else None
    overrides = overrides if isinstance(overrides, dict) else {}
    return {kind: _bounded(overrides, kind, DELIVERY_CAP_DEFAULTS, DELIVERY_CAP_MAXIMA) for kind in DELIVERY_CAP_DEFAULTS}


class NativeBudget:
    """Durable sliding-window run budgets; the owner skips only per-sender limits."""
    def __init__(self, state_path, preferences, clock=time.time):
        path = Path(state_path)
        self.path = path / BUDGET_NAME if path.is_dir() else path
        self.limits = budget_limits(preferences)
        owner = preferences.get('owner_id') if isinstance(preferences, dict) else None
        self.owner = owner if isinstance(owner, str) and owner else None
        self.clock = clock

    @contextmanager
    def _database(self):
        try:
            root = _private_root(self.path.parent)
            if root.name == '' or self.path.name in ('', '.', '..'):
                raise NativeAuditError('Native budget state must use a safe local file.')
            for name in (self.path, Path(str(self.path) + '-journal'), Path(str(self.path) + '-wal'), Path(str(self.path) + '-shm')):
                _regular(name)
            if not self.path.exists():
                try:
                    os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600))
                except FileExistsError:
                    _regular(self.path)
            with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('PRAGMA synchronous=FULL')
                db.executescript('''
                    CREATE TABLE IF NOT EXISTS reservations(
                        token TEXT PRIMARY KEY, sender TEXT NOT NULL, owner INTEGER NOT NULL,
                        created REAL NOT NULL, released REAL);
                    CREATE INDEX IF NOT EXISTS reservations_window ON reservations(created);
                    CREATE INDEX IF NOT EXISTS reservations_sender ON reservations(sender,created);
                ''')
                yield db
        except NativeAuditError:
            raise
        except (OSError, ValueError, TypeError, sqlite3.Error):
            raise NativeAuditError(REASONS['unavailable']) from None

    @staticmethod
    def _refusal(reason, retry_after):
        return {'allowed': False, 'reason': REASONS[reason], 'retry_after': max(1, math.ceil(retry_after)), 'token': None}

    def reserve(self, sender_id):
        if (not isinstance(sender_id, str) or not sender_id or len(sender_id) > 512
                or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in sender_id)):
            return {'allowed': False, 'reason': REASONS['sender'], 'retry_after': 0, 'token': None}
        sender = hashlib.sha256(sender_id.encode('utf-8')).hexdigest()
        owner = self.owner is not None and secrets.compare_digest(sender_id, self.owner)
        try:
            now = float(self.clock())
            with self._database() as db:
                db.execute('BEGIN IMMEDIATE')
                try:
                    db.execute('DELETE FROM reservations WHERE created<? AND (released IS NOT NULL OR created<?)',
                               (now - BUDGET_RETENTION_SECONDS, now - BUDGET_RETENTION_SECONDS - STALE_RESERVATION_SECONDS))
                    refusal = self._check(db, sender, owner, now)
                    if refusal is not None:
                        db.execute('ROLLBACK')
                        return refusal
                    token = secrets.token_hex(16)
                    db.execute('INSERT INTO reservations(token,sender,owner,created) VALUES (?,?,?,?)', (token, sender, int(owner), now))
                    db.execute('COMMIT')
                except BaseException:
                    if db.in_transaction:
                        db.execute('ROLLBACK')
                    raise
        except (NativeAuditError, TypeError, ValueError):
            return {'allowed': False, 'reason': REASONS['unavailable'], 'retry_after': 0, 'token': None}
        return {'allowed': True, 'reason': REASONS['allowed'], 'retry_after': 0, 'token': token}

    def _check(self, db, sender, owner, now):
        limits = self.limits
        active = db.execute('SELECT COUNT(*),MIN(created) FROM reservations WHERE released IS NULL AND created>?',
                            (now - STALE_RESERVATION_SECONDS,)).fetchone()
        if active[0] >= limits['native_queue_depth']:
            return self._refusal('queue', QUEUE_RETRY_SECONDS)
        if not owner:
            for reason, window, key in (('sender_hour', HOUR, 'native_runs_per_sender_hour'),
                                        ('sender_day', DAY, 'native_runs_per_sender_day')):
                refusal = self._window(db, 'sender=? AND owner=0 AND ', (sender,), now, window, limits[key], reason)
                if refusal is not None:
                    return refusal
        return self._window(db, '', (), now, DAY, limits['native_runs_per_day'], 'global_day')

    def _window(self, db, condition, arguments, now, window, limit, reason):
        rows = db.execute(f'SELECT created FROM reservations WHERE {condition}created>? ORDER BY created DESC LIMIT ?',
                          (*arguments, now - window, max(limit, 1))).fetchall()
        if len(rows) < limit:
            return None
        # The oldest run still holding the limit leaves the window first.
        oldest = rows[limit - 1][0] if limit else now
        return self._refusal(reason, oldest + window - now if limit else window)

    def release(self, token):
        if not isinstance(token, str) or not re.fullmatch(r'[0-9a-f]{32}', token):
            return False
        try:
            with self._database() as db:
                cursor = db.execute('UPDATE reservations SET released=? WHERE token=? AND released IS NULL', (float(self.clock()), token))
                return cursor.rowcount == 1
        except (NativeAuditError, TypeError, ValueError):
            return False
