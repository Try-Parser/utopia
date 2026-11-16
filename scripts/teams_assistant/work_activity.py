"""Bounded local work reports and documents; never an arbitrary file tool.

Session text is reported work, not independent proof of execution. Only final
assistant prose is eligible; metadata, prompts and tool payloads never become
sources. Roots are injected by offline tests, not by incoming chat messages.
"""
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import sqlite3
from contextlib import closing
import time
import urllib.parse

from .knowledge import Source, _clean, _has_symlink, _read_file, _tokens, EXCLUDED_PARTS, EXCLUDED_NAMES, SECRET_LINE
from .privacy import contains_sensitive_material, contains_sensitive_configuration

MAX_VISITED = 1800
MAX_SESSIONS = 32
MAX_BYTES = 4 * 1024 * 1024
MAX_TAIL = 256 * 1024
MAX_LINE = 64 * 1024
MAX_SECONDS = 2.0
MAX_REPORTS = 8
MAX_OVERHEAD = 128 * 1024
DOCUMENT_EXTENSIONS = {'.md', '.txt', '.rst', '.adoc'}
PRIVATE_PARTS = EXCLUDED_PARTS | {'personal', 'photos', 'pictures', 'downloads', 'appdata', 'auth', 'authentication', 'backups'}
PRIVATE_TEXT = re.compile(r'(?i)\b(?:personal (?:files?|data|email|phone|address)|home address|bank account|credit card|passport|medical records?|date of birth)\b')
LOCAL_PATH = re.compile(r'(?i)(?:[a-z]:[\\/][^\s\]\)\}>\"\x27,;]+|(?<![:\w])/(?:home|users|mnt|tmp|workspace|root|var|etc|opt|data|srv)/[^\s\]\)\}>\"\x27,;]+)')


def _safe_text(text, limit=2800):
    if not isinstance(text, str) or PRIVATE_TEXT.search(text):
        return ''
    if contains_sensitive_configuration(text) and (re.search(r"[:=]\s*[|>]|:[ \t]*[\r\n]", text) or '<![CDATA[' in text or re.search(r"<[A-Za-z_][^>]*>[^<]*[\r\n]", text)):
        return ''
    # Entire secret-bearing lines are omitted, not sent onward with the value.
    text = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)', '[redacted private key]', text)
    text = re.sub(r'(?i)file://\S+|https?://(?:localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+)(?::[0-9]+)?[^\s]*', '[local address]', text)
    text = re.sub(r'\\\\[^\s]+', '[local path]', text)
    lines = [line for line in text.splitlines() if not SECRET_LINE.search(line) and not contains_sensitive_material(line)]
    return LOCAL_PATH.sub('[local path]', _clean('\n'.join(lines), limit))


def _regular(path, root):
    try:
        info = path.stat(follow_symlinks=False)
        reparse = getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
        return not reparse and not _has_symlink(path) and path.resolve().is_relative_to(root.resolve()) and stat.S_ISREG(info.st_mode)
    except (OSError, ValueError):
        return False


def _local_file_path(value):
    """Normalize a local file URI without accepting remote or traversing URIs."""
    if not isinstance(value, str) or len(value) > 4096 or any(ord(char) < 32 for char in value):
        raise ValueError('Invalid local activity location')
    if not value.lower().startswith('file:'):
        return value
    uri = urllib.parse.urlsplit(value)
    if uri.scheme != 'file' or uri.netloc or uri.query or uri.fragment or not uri.path.startswith('/'):
        raise ValueError('Remote activity location denied')
    if re.search(r'%(?:2f|5c|00)|%(?![0-9a-f]{2})', uri.path, re.I):
        raise ValueError('Encoded path structure denied')
    path = urllib.parse.unquote(uri.path, encoding='utf-8', errors='strict')
    if '\\' in path or '..' in PurePosixPath(path).parts or '..' in PureWindowsPath(path).parts:
        raise ValueError('Activity traversal denied')
    if re.match(r'^/[A-Za-z]:/', path):
        path = path[1:]
    return path


def _operation_path(value, base=None):
    try:
        path = Path(_local_file_path(value))
        if not path.is_absolute():
            path = (base or Path.cwd()) / path
        path = path.absolute()
        return None if _has_symlink(path) else path
    except (ValueError, OSError, UnicodeError):
        return None


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _fair(items, key):
    groups = {}
    for item in items:
        groups.setdefault(key(item), []).append(item)
    result = []
    while any(groups.values()):
        for values in groups.values():
            if values:
                result.append(values.pop(0))
    return result


def _internal_header(metadata):
    for raw in metadata.splitlines()[:8]:
        try:
            row = json.loads(raw)
            payload = row.get('payload', {}) if isinstance(row, dict) else {}
            if row.get('type') == 'session_meta' and isinstance(payload, dict):
                source = payload.get('source')
                return isinstance(source, dict) and 'subagent' in source or source == 'subagent'
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue
    return False


class WorkActivity:
    def __init__(self, config, roots=None, clock=None):
        self.config = config
        self.repositories = list(config.get('repositories', []))[:100]
        home = Path.home()
        self.roots = roots if roots is not None else {'codex': [home / '.codex' / 'sessions', home / '.codex' / 'archived_sessions'], 'claude': [home / '.claude' / 'projects']}
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._status = {'state': 'not_checked'}
        # Only the broker supplies the fixed discovered work-collection root.
        # Incoming messages/configuration never select an arbitrary parent.
        self.collection_roots = ()

    def status(self):
        return json.loads(json.dumps(self._status))

    def _projects(self):
        result = []
        from .behavior import reply_behavior
        folders = reply_behavior(self.config).get('work_folders', [])
        for item in self.repositories:
            try:
                root = Path(item['root']).expanduser().absolute()
                names = [str(item.get('name') or root.name), *item.get('aliases', [])[:10]]
                result.append((root, names))
            except (KeyError, TypeError, ValueError):
                continue
        for value in folders:
            root = Path(value).expanduser().absolute()
            if all(root != item[0] for item in result):
                result.append((root, [root.name]))
        return result

    def _files(self, root, suffixes, deadline, *, documents=False, priority=(), budget=None, skip_dirs=()):
        budget = budget if budget is not None else [MAX_VISITED]
        if _has_symlink(root) or not root.is_dir():
            return
        pending = [root]
        while pending:
            directory = pending.pop()
            try:
                if _has_symlink(directory):
                    self._partial = True
                    continue
                with os.scandir(directory) as entries:
                    for entry in entries:
                        budget[0] -= 1
                        if budget[0] <= 0 or time.monotonic() > deadline:
                            self._partial = True
                            return
                        path = Path(entry.path)
                        # DirEntry caches lstat metadata. Full ancestor and open
                        # identity checks belong to selected reads, not every
                        # discovered historical filename on the workstation.
                        info = entry.stat(follow_symlinks=False)
                        if entry.is_symlink() or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            if entry.name.lower() in skip_dirs:
                                continue
                            if not documents or entry.name.lower() not in PRIVATE_PARTS and not entry.name.startswith('.'):
                                pending.append(path)
                        elif path.suffix.lower() in suffixes and stat.S_ISREG(info.st_mode):
                            yield path
                if priority:
                    pending.sort(key=lambda path: sum(value in re.sub(r'[^a-z0-9]', '', path.name.lower()) for value in priority))
            except OSError:
                self._partial = True

    def _indexed_sessions(self, root, since, deadline):
        """Fixed Codex metadata only; no titles, prompts, memory or arbitrary DB."""
        if root.name not in ('sessions', 'archived_sessions'):
            return []
        database = root.parent / 'state_5.sqlite'
        if database in self._index_seen:
            return []
        self._index_seen.add(database)
        try:
            if not _regular(database, root.parent) or database.stat().st_size > 4 * 1024 * 1024:
                return []
            before = database.stat()
            if self._bytes + before.st_size > MAX_BYTES or time.monotonic() >= deadline:
                self._partial = True
                return []
            self._bytes += before.st_size
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as connection:
                connection.execute('PRAGMA query_only=ON')
                connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                rows = connection.execute("SELECT substr(rollout_path,1,4097),updated_at FROM threads WHERE updated_at>=? AND source NOT LIKE '%subagent%' ORDER BY updated_at DESC LIMIT 64", (int(since.timestamp()),)).fetchall()
            after = database.stat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or _has_symlink(database):
                raise ValueError('Changed metadata index')
            result = []
            for value, _updated in rows:
                if isinstance(value, str) and len(value) <= 4096:
                    if value.startswith('\\\\?\\') and re.match(r'^[A-Za-z]:[\\/]', value[4:]):
                        value = value[4:]  # Native local-drive extended prefix.
                    path = Path(value).absolute()
                    if _regular(path, root):
                        result.append(path)
            return result
        except (OSError, ValueError, sqlite3.Error):
            self._partial = True
            return []

    def _historical_end(self, stream, size, requested_end, deadline):
        """Bounded timestamp-assisted window, never a complete-history claim."""
        self._partial = True
        low, high, used = 0, size, 0
        observations = []
        anchors = []
        misses = 0
        fractions = (0.5, 0.75, 0.875, 0.9375, 0.96875, 0.984375, 0.9921875, 0.99609375,
                     0.25, 0.625, 0.8125, 0.90625, 0.953125, 0.9765625, 0.98828125, 0.994140625)
        prefix = re.compile(rb'^\{\s*(?:"type"\s*:\s*"[^"\r\n]{0,80}"\s*,\s*)?"timestamp"\s*:\s*"([^"\r\n]{10,50})"')
        for _ in range(16):
            if high - low <= MAX_TAIL // 2 or used >= 128 * 1024 or time.monotonic() >= deadline:
                break
            middle = low + int((high - low) * fractions[min(misses, len(fractions) - 1)])
            offset = max(low, middle - 4096)
            amount = min(8192, min(128 * 1024, getattr(self, "_probe_allowance", MAX_OVERHEAD)) - used, max(0, MAX_BYTES - self._bytes))
            if amount < 512:
                break
            stream.seek(offset)
            block = stream.read(amount)
            self._bytes += len(block)
            used += len(block)
            positions = [match.end() for match in re.finditer(b'\n', block)]
            probes = []
            for position in positions:
                match = prefix.match(block[position:position + 256])
                at = None
                if match:
                    at = _stamp(match[1].decode('ascii', errors='strict'))
                else:
                    # Claude puts parent/cwd/message fields before timestamp.
                    # Only decode a complete bounded top-level JSON row; a
                    # nested timestamp or truncated tool payload is no index.
                    newline = block.find(b'\n', position)
                    if newline >= 0:
                        try:
                            row = json.loads(block[position:newline])
                            if isinstance(row, dict):
                                at = _stamp(row.get('timestamp'))
                        except (ValueError, UnicodeError, TypeError, RecursionError):
                            pass
                if at is not None:
                    if requested_end - timedelta(days=1) <= at < requested_end:
                        anchors.append((offset + position, at))
                    probes.append((abs(offset + position - middle), offset + position, at))
            if not probes:
                # A huge single row may contain no aligned timestamp. Spend
                # another bounded probe nearby instead of skipping its bytes
                # using an unbounded readline or assuming nested timestamps.
                misses += 1
                continue
            misses = 0
            _distance, position, at = min(probes)
            observations.append((position, at))
            ordered = sorted(observations)
            if any(left[1] > right[1] for left, right in zip(ordered, ordered[1:])):
                break  # Non-monotonic logs remain partial, never full scans.
            if at < requested_end:
                low = max(low + 1, position)
            else:
                high = min(high - 1, position)
        if anchors:
            position, _at = max(anchors, key=lambda item: (item[1], item[0]))
            if high - position > MAX_TAIL:
                # Retain an actual target-day row instead of a distant after-
                # day bound across a giant tool/image row. The preceding byte
                # makes independent window trimming keep that aligned row.
                high = min(size, position + MAX_TAIL - 1)
        return max(0, min(size, high))

    def _session(self, path, root, *, metadata_only=False, before=None, deadline=None, alternate=False):
        # One descriptor protects metadata and tail against replacement/races.
        expected = path.resolve()
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            current = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(opened.st_mode) or not _regular(path, root) or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError('Unsafe work report')
            # Header metadata is usually the first small line. Reading a full
            # 64 KiB from every session wastes the shared evidence byte budget
            # on user/tool rows that will never be eligible evidence.
            headers, header_bytes = [], 0
            for _ in range(8):
                remaining = min(MAX_LINE - header_bytes, MAX_OVERHEAD - self._parent_overhead.get(path, 0) - header_bytes, MAX_BYTES - self._bytes - header_bytes)
                if remaining <= 0:
                    self._partial = True
                    break
                raw = stream.readline(remaining)
                if not raw:
                    break
                header_bytes += len(raw)
                if header_bytes > MAX_LINE:
                    break
                headers.append(raw)
                try:
                    row = json.loads(raw)
                    payload = row.get('payload', {}) if isinstance(row, dict) else {}
                    if isinstance(row, dict) and (isinstance(row.get('cwd'), str) or row.get('type') == 'session_meta' and isinstance(payload, dict) and isinstance(payload.get('cwd'), str)):
                        break
                except (ValueError, TypeError, RecursionError):
                    continue
            metadata = b''.join(headers)
            self._bytes += header_bytes
            self._parent_overhead[path] = self._parent_overhead.get(path, 0) + header_bytes
            end = opened.st_size
            if alternate:
                self._partial = True
                end = max(0, min(opened.st_size, self._window_ends.get(path, opened.st_size) - MAX_TAIL))
            elif before is not None and opened.st_mtime >= before.timestamp() and not metadata_only:
                self._probe_allowance = MAX_OVERHEAD - self._parent_overhead[path]
                probe_start = self._bytes
                end = self._historical_end(stream, opened.st_size, before, deadline or time.monotonic() + MAX_SECONDS)
                self._parent_overhead[path] += self._bytes - probe_start
            if not metadata_only and not alternate:
                self._window_ends[path] = end
            start = max(0, end - MAX_TAIL)
            tail = b''
            if not metadata_only and self._window_counts.get(path, 0) < 2:
                stream.seek(start)
                tail = stream.read(min(MAX_TAIL, end - start, max(0, MAX_BYTES - self._bytes)))
                self._bytes += len(tail)
                if tail:
                    self._window_counts[path] = self._window_counts.get(path, 0) + 1
                if start:
                    self._partial = True
                    tail = tail.partition(b'\n')[2]
                if end < opened.st_size:
                    # Each non-file-edge window is trimmed independently. Never
                    # splice fragments into a counterfeit JSON record.
                    tail = tail.rpartition(b'\n')[0] + b'\n' if b'\n' in tail else b''
            current = path.stat(follow_symlinks=False)
            if not _regular(path, root) or path.resolve() != expected or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError('Changed work report')
        return metadata, tail

    def search(self, question, hints=(), *, day=None, force=False):
        from .behavior import reply_behavior, is_work_activity_request, is_daily_status
        from .activity_dates import resolve_day
        if not reply_behavior(self.config)['daily_activity']:
            self._status = {'state': 'disabled'}
            return []
        if not force and day is None and not is_work_activity_request(question):
            self._status = {'state': 'not_requested'}
            return []
        now = self.clock()
        if isinstance(now, (int, float)):
            now = datetime.fromtimestamp(now).astimezone()
        if now.tzinfo is None:
            now = now.astimezone()
        try:
            requested_day = resolve_day(question, now, explicit=day)
        except ValueError:
            if force or day is not None or is_work_activity_request(question):
                raise
            self._status = {'state': 'not_requested'}
            return []
        if not force and requested_day is None and not is_work_activity_request(question):
            self._status = {'state': 'not_requested'}
            return []
        target = datetime.fromisoformat(requested_day).date() if requested_day else now.date()
        target_start = datetime.combine(target, datetime.min.time(), tzinfo=now.tzinfo)
        target_end = target_start + timedelta(days=1)
        current_request = requested_day is None and (not is_daily_status(question) or bool(re.search(r'\b(?:now|currently|current|ongoing|active|session|agents?)\b', question, re.I)))
        recent_start = now - timedelta(hours=2)
        candidate_start = min(target_start, recent_start) if current_request else target_start
        self._partial, self._bytes = False, 0
        self._index_seen = set()
        self._parent_overhead, self._window_ends, self._window_counts = {}, {}, {}
        self._provider_paths = {}
        roots_found = set()
        deadline = time.monotonic() + MAX_SECONDS
        projects = self._projects()
        discovery_deadline = time.monotonic() + MAX_SECONDS * 0.4
        candidates, unavailable, found_roots = [], 0, 0
        root_count = max(1, sum(len(values) if isinstance(values, (list, tuple)) else 1 for values in self.roots.values()))
        for provider, roots in self.roots.items():
            for value in roots if isinstance(roots, (list, tuple)) else [roots]:
                root = Path(value).absolute()
                if not root.exists():
                    continue
                if _has_symlink(root) or not root.is_dir():
                    unavailable += 1
                    continue
                found_roots += 1
                roots_found.add(provider)
                scan_roots = [root]
                priority = ()
                if provider == 'codex':
                    # Codex stores sessions by UTC creation date. A local day
                    # may overlap two UTC dates; inspect those known directories
                    # first. Older sessions can still be active today, so a
                    # bounded fallback inspects their modification timestamps.
                    days = {target_start.astimezone(timezone.utc).date(), (target_end - timedelta(microseconds=1)).astimezone(timezone.utc).date()}
                    if current_request:
                        days.add(recent_start.astimezone(timezone.utc).date())
                    dated = [root / day.strftime('%Y/%m/%d') for day in sorted(days, reverse=True)]
                    present = [item for item in dated if item.is_dir() and not _has_symlink(item)]
                    if present:
                        scan_roots = present + [root]
                elif provider == 'claude':
                    # Claude encodes workspace paths in project folder names.
                    # Priority is a performance hint; parsed cwd and project
                    # linkage still decide authority after a safe open.
                    priority = tuple(dict.fromkeys(re.sub(r'[^a-z0-9]', '', str(path).lower()) for project, _ in projects for path in (project, project.parent)))
                root_deadline = min(discovery_deadline, time.monotonic() + MAX_SECONDS * 0.4 / root_count)
                visit_budget, seen = [MAX_VISITED], set()
                if provider == 'codex':
                    for indexed in self._indexed_sessions(root, candidate_start, root_deadline):
                        modified = indexed.stat().st_mtime
                        primary = target_start.timestamp() <= modified < target_end.timestamp()
                        candidates.append((modified, provider, root, indexed, primary))
                        seen.add(indexed)
                for scan_root in scan_roots:
                    for path in self._files(scan_root, {'.jsonl'}, root_deadline, priority=priority, budget=visit_budget, skip_dirs=('subagents',) if provider == 'claude' else ()):
                        if path in seen or provider == 'claude' and 'subagents' in path.relative_to(root).parts:
                            continue
                        seen.add(path)
                        try:
                            modified = path.stat().st_mtime
                            if modified >= candidate_start.timestamp():
                                target_modified = target_start.timestamp() <= modified < target_end.timestamp()
                                candidates.append((modified, provider, root, path, target_modified))
                        except OSError:
                            self._partial = True
        # Internal spawned sessions do not spend the owner tail/report slots.
        ordered = sorted(candidates, key=lambda item: (not item[4], -item[0]))
        eligible = []
        for candidate in _fair(ordered, lambda item: item[1])[:96]:
            if self._bytes + MAX_LINE > MAX_BYTES or time.monotonic() >= deadline:
                self._partial = True
                break
            _modified, provider, root, path, _primary = candidate
            try:
                metadata, _tail = self._session(path, root, metadata_only=True)
                if provider == 'codex' and _internal_header(metadata):
                    continue
                eligible.append(candidate)
            except (OSError, ValueError, UnicodeError, RecursionError):
                unavailable += 1
        if len(ordered) > 96 or len(eligible) > MAX_SESSIONS:
            self._partial = True
        reports = []
        for _, provider, root, path, _primary in _fair(eligible, lambda item: item[1])[:MAX_SESSIONS]:
            if self._bytes + MAX_TAIL + MAX_LINE > MAX_BYTES or time.monotonic() > deadline:
                self._partial = True
                break
            try:
                self._provider_paths[path] = provider
                metadata, tail = self._session(path, root, before=target_end if target_end <= now else None, deadline=deadline)
                cwd = None
                for raw in metadata.splitlines()[:8]:
                    try:
                        row = json.loads(raw)
                        if not isinstance(row, dict):
                            continue
                        payload = row.get('payload', {})
                        value = payload.get('cwd') if row.get('type') == 'session_meta' and isinstance(payload, dict) else row.get('cwd') if provider == 'claude' else None
                        if isinstance(value, str):
                            cwd = Path(value).absolute()
                            break
                    except (ValueError, TypeError, RecursionError):
                        continue
                if cwd is None or _has_symlink(cwd):
                    continue
                approved = [(project, names, cwd == project or cwd.is_relative_to(project)) for project, names in projects if cwd == project or cwd.is_relative_to(project) or project.is_relative_to(cwd)]
                def windows():
                    yield tail
                    has_report = any(record[2] == provider and (': visible work update ' in record[1].title or ': reported work ' in record[1].title) for record in reports)
                    if target_end <= now and not has_report and time.monotonic() < deadline and self._bytes + MAX_TAIL <= MAX_BYTES:
                        _metadata, extra = self._session(path, root, before=target_end, deadline=deadline, alternate=True)
                        if extra:
                            yield extra
                for window in windows():
                    for raw in window.splitlines():
                        if len(raw) > MAX_LINE:
                            self._partial = True
                            continue
                        try:
                            row = json.loads(raw)
                        except (ValueError, TypeError, RecursionError):
                            continue
                        if not isinstance(row, dict):
                            continue
                        at = _stamp(row.get('timestamp'))
                        if at is None or at > now or not (target_start <= at < target_end or current_request and at >= recent_start):
                            continue
                        payload = row.get('payload', {}) if provider == 'codex' else row.get('message', {})
                        if not isinstance(payload, dict):
                            continue
                        text, kind, bindings = '', 'reported work', approved
                        if provider == 'codex' and row.get('type') == 'event_msg':
                            item = payload.get('item', {})
                            if payload.get('type') not in ('item_started', 'item_completed') or not isinstance(item, dict):
                                continue
                            if item.get('type') == 'AgentMessage' and item.get('phase') in ('commentary', 'final_answer'):
                                content = item.get('content', [])
                                if not isinstance(content, list) or not all(isinstance(block, dict) and block.get('type') == 'Text' and isinstance(block.get('text'), str) for block in content):
                                    continue
                                text = '\n'.join(block['text'] for block in content)
                                kind = 'visible work update'
                            elif item.get('type') == 'CommandExecution' and item.get('status') in ('completed', 'failed', 'in_progress', 'running'):
                                # Only cwd determines project binding. Never inspect
                                # command, parsed arguments, output or process IDs.
                                item_cwd = item.get('cwd')
                                if not isinstance(item_cwd, str):
                                    continue
                                operation_root = _operation_path(item_cwd)
                                if operation_root is None:
                                    continue
                                bindings = [(project, names, True) for project, names in projects if operation_root == project or operation_root.is_relative_to(project)]
                                if not bindings:
                                    continue
                                status = {'completed': 'ended', 'failed': 'failed', 'in_progress': 'started', 'running': 'started'}[item['status']]
                                text = f'Observed local command stage: {status}. This does not establish which work, tests, feature or release completed.'
                                kind = 'observed operation stage'
                            else:
                                # Unknown shapes, Reasoning and internal delegation
                                # are not evidence.
                                continue
                        else:
                            if provider == 'codex':
                                eligible = row.get('type') == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'assistant' and payload.get('phase', payload.get('channel')) in ('final', 'final_answer')
                            else:
                                eligible = row.get('type') == 'assistant' and payload.get('role') == 'assistant' and payload.get('stop_reason') in (None, 'end_turn') and isinstance(payload.get('content'), list) and all(isinstance(item, dict) and item.get('type') == 'text' for item in payload['content'])
                            content = payload.get('content', [])
                            if not eligible or not isinstance(content, list):
                                continue
                            text = '\n'.join(item.get('text', '') for item in content if isinstance(item, dict) and item.get('type') in ('text', 'output_text') and isinstance(item.get('text'), str))
                        if kind in ('visible work update', 'reported work') and any(cwd == root and not _has_symlink(root) for root in self.collection_roots):
                            linked = any(direct or any(len(name) >= 3 and re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', text, re.I) for name in names) for _project, names, direct in bindings)
                            if not linked:
                                bindings = [(cwd, ['Local work projects'], True)]
                        for project, names, direct in bindings:
                            # Parent sessions often mix projects: only linked paragraphs
                            # qualify, never the whole parent-session final response.
                            chunks = [text] if direct else [part for part in re.split(r'(?<=[.!?])\s+|\n+', text) if any(len(name) >= 3 and re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', part, re.I) for name in names)]
                            for chunk in chunks:
                                safe = _safe_text(chunk)
                                if safe.strip():
                                    identity = hashlib.sha256((str(path) + at.isoformat() + safe).encode()).hexdigest()[:20]
                                    label = _safe_text(names[0], 80).replace('\n', ' ') or 'Approved project'
                                    period = target.isoformat() if requested_day else ('today' if at.astimezone(now.tzinfo).date() == now.date() else 'recently')
                                    reports.append((at, Source('activity-' + identity, f'{label}: {kind} {period}', f'Requested local work day {target.isoformat()}. Local {provider.title()} {kind} at {at.astimezone(now.tzinfo).strftime("%Y-%m-%d %H:%M")}. Reported activity only; not independently verified completion, test, merge or release.\n{safe}', '', 'activity'), provider))
            except (OSError, ValueError, UnicodeError, RecursionError, OverflowError):
                unavailable += 1
        reports.sort(key=lambda item: item[0], reverse=True)
        stages = [item for item in reports if ': observed operation stage ' in item[1].title]
        visible = [item for item in reports if ': visible work update ' in item[1].title]
        reported = [item for item in reports if ': reported work ' in item[1].title]
        if len(stages) > 2:
            self._partial = True
        reports = _fair(visible + reported + stages[:2], lambda item: item[2])
        unique = list({item[1].text: item[1] for item in reports}.values())
        if len(unique) > MAX_REPORTS:
            self._partial = True
        unique = unique[:MAX_REPORTS]
        providers = {}
        source_provider = {record[1].id: record[2] for record in reports}
        for name in ('codex', 'claude'):
            paths = [path for path, provider in self._provider_paths.items() if provider == name]
            genuine = [source for source in unique if source_provider.get(source.id) == name and (': visible work update ' in source.title or ': reported work ' in source.title)]
            observed = [source for source in unique if source_provider.get(source.id) == name and ': observed operation stage ' in source.title]
            providers[name] = {'state': ('partial' if self._partial or not genuine else 'available') if name in roots_found else 'not_found', 'parents_scanned': len(paths), 'windows': sum(self._window_counts.get(path, 0) for path in paths), 'work_records': len(genuine), 'returned_records': len(genuine), 'observed_stages': len(observed), 'partial': self._partial or not genuine}
        self._status = {'state': 'partial' if self._partial or unavailable else 'available' if found_roots else 'unavailable', 'reports': len(unique), 'bytes_scanned': self._bytes, 'bounded': self._partial, 'day': target.isoformat(), 'requested_day': requested_day, 'providers': providers}
        if unique:
            if self._status['state'] == 'partial':
                coverage = f"Coverage: bounded partial scan; not exhaustive for {target.isoformat()}. Other activity may be missing.\n"
                unique = [Source(item.id, item.title, coverage + item.text, item.url, item.origin) for item in unique]
            return unique
        recent_note = ' The current-context scan also considered recent observations across midnight.' if current_request else ''
        return [Source('activity-unavailable-' + target.isoformat(), f'Local work activity for {target.isoformat()}', f'No eligible local project work reports were found for requested local day {target.isoformat()} in this bounded scan.{recent_note} Activity may be unavailable or incomplete; missing reports do not establish that the machine or all session history is inaccessible. Do not invent completed work or repeatedly ask for a DSM when it is unavailable.', '', 'activity')]


    def documents(self, question, hints=(), exclude=()):
        """Read bounded work text only; no arbitrary desktop-wide recursion."""
        tokens = _tokens(' '.join(hints) + ' ' + question)
        if not tokens:
            return []
        self._partial, self._bytes = False, 0
        deadline = time.monotonic() + MAX_SECONDS
        sources, scanned, unavailable = [], 0, 0
        for root, names in self._projects():
            if time.monotonic() > deadline or scanned >= 300 or self._bytes >= MAX_BYTES:
                self._partial = True
                break
            try:
                if _has_symlink(root) or not root.is_dir():
                    unavailable += 1
                    continue
                for path in self._files(root, DOCUMENT_EXTENSIONS, deadline, documents=True):
                    if str(path.resolve()) in exclude:
                        continue
                    relative = path.relative_to(root)
                    if path.name.lower() in EXCLUDED_NAMES or re.search(r'(?i)(credential|secret|token|password|private|personal|session|transcript|auth)', path.name):
                        continue
                    scanned += 1
                    if scanned > 300 or self._bytes + 128 * 1024 > MAX_BYTES:
                        self._partial = True
                        break
                    if path.stat().st_size > 128 * 1024:
                        continue
                    data = _read_file(path, root, 128 * 1024)
                    self._bytes += len(data)
                    if b'\0' in data:
                        continue
                    raw = data.decode('utf-8', errors='strict')
                    if PRIVATE_TEXT.search(raw):
                        continue
                    safe = _safe_text(raw, 128 * 1024)
                    lines = safe.splitlines()
                    matching = [i for i, line in enumerate(lines) if any(token in line.lower() for token in tokens)]
                    if not matching:
                        continue
                    i = max(matching, key=lambda i: sum(token in lines[i].lower() for token in tokens))
                    snippet = '\n'.join(lines[max(0, i-2):i+16])[:2800]
                    score = sum(token in safe.lower() for token in tokens)
                    identity = hashlib.sha256((str(root) + str(relative)).encode() + data).hexdigest()[:20]
                    label = _safe_text(names[0], 80).replace('\n', ' ') or 'Approved work folder'
                    sources.append((score, Source('document-' + identity, f'{label}: local work document', 'Local work document; may be an unverified plan or notes, not proof of completed work.\n' + snippet, '', 'document')))
            except (OSError, ValueError, UnicodeError, RecursionError, OverflowError):
                unavailable += 1
        self.document_status = {'state': 'partial' if self._partial or unavailable else 'available', 'files_scanned': min(scanned, 300), 'bounded': self._partial, 'formats': ['md', 'txt', 'rst', 'adoc']}
        return [item[1] for item in sorted(sources, key=lambda item: -item[0])[:4]]


# ---------------------------------------------------------------- ticket-centric owner history

TICKET_DAYS = 60
TICKET_SESSIONS = 8
TICKET_SECONDS = 14.0
TICKET_FILE_BYTES = 160 * 1024 * 1024
TICKET_WINDOW = 1024 * 1024
TICKET_SCAN_BYTES = 4 * 1024 * 1024 * 1024
TICKET_EXCERPT = 1200
TICKET_MEMORY_EXCERPT = 4096  # owner_memory bodies are already capped here: keep the whole note.
_HISTORY_BYTES = 8 * 1024 * 1024
_TICKET_KEY = re.compile(r'\A[A-Z][A-Z0-9_]{0,20}-[1-9][0-9]{0,10}\Z')
_CAVEAT = 'Reported owner activity; the excerpt is the session\'s own report, not independent proof of completion.'


def _key_pattern(key):
    return re.compile(r'(?<![A-Za-z0-9])' + re.escape(key) + r'(?![0-9])', re.I)


def _owner_identities():
    """The owner's git identity (name and e-mail local part), lower-cased, for authorship of commits."""
    import subprocess
    values = set()
    for field in ('user.name', 'user.email'):
        try:
            result = subprocess.run(['git', 'config', '--global', field], capture_output=True, text=True, timeout=5,
                                    stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            value = result.stdout.strip().lower()
        except (OSError, subprocess.SubprocessError):
            value = ''
        if value:
            values.add(value.split('@', 1)[0] if field == 'user.email' else value)
    return values


def _tail_reports(path, provider, key, *, limit=TICKET_WINDOW, around=None):
    """Final assistant reports naming the key: read forward from its first mention (the request), else the tail."""
    try:
        with open(path, 'rb') as stream:
            size = stream.seek(0, os.SEEK_END)
            start = max(0, min(around - 4096, size - limit)) if isinstance(around, int) else max(0, size - limit)
            stream.seek(start)
            tail = stream.read(limit)
    except OSError:
        return []
    if start:
        tail = tail.partition(b'\n')[2]
    if start + limit < size:
        tail = tail.rpartition(b'\n')[0]
    found = []
    for raw in tail.splitlines():
        if len(raw) > MAX_LINE:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        at, text = _stamp(row.get('timestamp')), ''
        if provider == 'claude':
            message = row.get('message', {})
            if (row.get('type') == 'assistant' and isinstance(message, dict) and message.get('role') == 'assistant'
                    and message.get('stop_reason') in (None, 'end_turn') and isinstance(message.get('content'), list)):
                text = '\n'.join(item.get('text', '') for item in message['content'] if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str))
        else:
            payload = row.get('payload', {})
            item = payload.get('item', {}) if isinstance(payload, dict) else {}
            if (row.get('type') == 'response_item' and isinstance(payload, dict) and payload.get('type') == 'message'
                    and payload.get('role') == 'assistant' and payload.get('phase', payload.get('channel')) in ('final', 'final_answer')):
                text = '\n'.join(item.get('text', '') for item in payload.get('content', []) if isinstance(item, dict) and isinstance(item.get('text'), str))
            elif (row.get('type') == 'event_msg' and isinstance(payload, dict) and payload.get('type') == 'item_completed' and isinstance(item, dict)
                    and item.get('type') == 'AgentMessage' and item.get('phase') == 'final_answer' and isinstance(item.get('content'), list)):
                # The same visible final-answer shape the day-scoped activity scan already trusts.
                text = '\n'.join(block.get('text', '') for block in item['content'] if isinstance(block, dict) and block.get('type') == 'Text' and isinstance(block.get('text'), str))
        if text.strip() and at is not None:
            found.append((at, text))
    # Reports that name the key are best; otherwise the reports after its first mention are that work's reports
    # (live: the ENG-1204 save-check reports say "#58"/"save-check" without repeating the key).
    pattern = _key_pattern(key)
    naming = [item for item in found if pattern.search(item[1])]
    return naming[-1:] or (found[-1:] if isinstance(around, int) else [])


def _excerpt(text, key, limit=TICKET_EXCERPT):
    """A bounded excerpt centred on the key (or the report opening), privacy-filtered."""
    match = _key_pattern(key).search(text)
    start = 0 if len(text) <= limit else max(0, (match.start() if match else 0) - limit // 3)
    return _safe_text(text[start:start + limit], limit)


def _transcript_files(home, since):
    """Top-level owner session transcripts modified since `since`, newest first (never subagent sessions)."""
    files = []
    for provider, root, pattern in (('claude', home / '.claude' / 'projects', '*/*.jsonl'),
                                    ('codex', home / '.codex' / 'sessions', '*/*/*/*.jsonl'),
                                    ('codex', home / '.codex' / 'archived_sessions', '*.jsonl')):
        try:
            if _has_symlink(root) or not root.is_dir():
                continue
            for path in root.glob(pattern):
                try:
                    info = path.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_mtime >= since.timestamp() and 'subagents' not in path.parts:
                    files.append((info.st_mtime, provider, path))
        except OSError:
            continue
    return sorted(files, key=lambda item: -item[0])


def _ticket_sessions(home, keys, since, deadline, *, byte_budget=TICKET_SCAN_BYTES):
    """{key: [(mtime, provider, path)]}: transcripts whose bytes mention the key (bounded chunked scan)."""
    needles = {key: key.encode() for key in keys}
    found, scanned, partial, days = {key: [] for key in keys}, 0, False, {key: set() for key in keys}
    for mtime, provider, path in _transcript_files(home, since):
        if time.monotonic() > deadline or scanned > byte_budget or all(len(found[key]) >= TICKET_SESSIONS for key in keys):
            partial = partial or time.monotonic() > deadline or scanned > byte_budget
            break
        day = datetime.fromtimestamp(mtime).date()
        pending = {key for key in keys if len(found[key]) < TICKET_SESSIONS and day not in days[key]}
        if not pending:
            continue
        last, offset = {}, 0  # First mention per key.
        try:
            with open(path, 'rb') as stream:
                previous = b''
                while offset < TICKET_FILE_BYTES:
                    chunk = stream.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    scanned += len(chunk)
                    window = previous + chunk
                    for key in list(pending):
                        position = window.find(needles[key])
                        if position >= 0:
                            last[key] = offset - len(previous) + position
                            pending.discard(key)
                    if not pending:
                        break
                    previous = chunk[-32:]
                    offset += len(chunk)
                    if time.monotonic() > deadline:
                        partial = True
                        break
        except OSError:
            continue
        for key, position in last.items():
            found[key].append((mtime, provider, path, position))
            days[key].add(day)
    return found, partial


def _codex_ticket_sessions(home, keys, since):
    """Codex threads whose title, first message, preview or branch name a key (fixed state index, read-only)."""
    database = home / '.codex' / 'state_5.sqlite'
    result = {key: [] for key in keys}
    try:
        if _has_symlink(database) or not database.is_file():
            return result
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.5)) as connection:
            connection.execute('PRAGMA query_only=ON')
            for key in keys:
                like = '%' + key + '%'
                rows = connection.execute(
                    "SELECT substr(rollout_path,1,4097),updated_at,substr(cwd,1,1024),substr(git_branch,1,200) FROM threads "
                    "WHERE updated_at>=? AND source NOT LIKE '%subagent%' AND (title LIKE ? OR first_user_message LIKE ? OR preview LIKE ? "
                    "OR git_branch LIKE ?) ORDER BY updated_at DESC LIMIT ?",
                    (int(since.timestamp()), like, like, like, like, TICKET_SESSIONS)).fetchall()
                for value, updated, cwd, branch in rows:
                    if isinstance(value, str):
                        value = value[4:] if value.startswith('\\\\?\\') else value
                        path = Path(value)
                        if path.is_file() and not _has_symlink(path):
                            result[key].append((float(updated or 0), path, cwd, branch))
    except (OSError, sqlite3.Error, ValueError):
        pass
    return result


def _session_cwd(path, provider):
    try:
        with open(path, 'rb') as stream:
            for _ in range(8):
                raw = stream.readline(MAX_LINE)
                if not raw:
                    break
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                payload = row.get('payload', {}) if isinstance(row, dict) else {}
                value = payload.get('cwd') if provider == 'codex' and isinstance(payload, dict) else row.get('cwd') if isinstance(row, dict) else None
                if isinstance(value, str):
                    return value
    except OSError:
        pass
    return None


def _project_label(cwd):
    if not isinstance(cwd, str) or not cwd:
        return 'an unknown folder'
    parts = [part for part in re.split(r'[\\/]+', cwd) if part]
    return '/'.join(parts[-2:])[:80] if parts else 'an unknown folder'


def ticket_work_history(keys, *, repositories=(), home=None, clock=None, days=TICKET_DAYS, memory=None):
    """Owner evidence about these Jira keys across time: Claude/Codex session reports, saved memory, git.

    Returns (sources, status). Sources are origin 'activity' only when they are the owner's own work
    (his sessions, his memory notes, his commits); other authors' commits are origin 'local'.
    """
    keys = [key for key in dict.fromkeys(keys) if isinstance(key, str) and _TICKET_KEY.fullmatch(key)][:3]
    home = Path(home) if home is not None else Path.home()
    now = (clock or (lambda: datetime.now().astimezone()))()
    if isinstance(now, (int, float)):
        now = datetime.fromtimestamp(now).astimezone()
    since = now - timedelta(days=max(1, min(int(days), 180)))
    deadline = time.monotonic() + TICKET_SECONDS
    sources, status = [], {'keys': keys, 'days': int(days), 'sessions': 0, 'memory_notes': 0, 'commits': 0, 'branches': 0, 'partial': False}
    if not keys:
        return sources, status
    scanned, partial = _ticket_sessions(home, keys, since, time.monotonic() + TICKET_SECONDS * 0.5)
    codex = _codex_ticket_sessions(home, keys, since)
    status['partial'] = status['partial'] or partial
    excerpts = set()
    for key in keys:
        candidates = [(stamp, path, provider, None, None, position) for stamp, provider, path, position in scanned.get(key, [])]
        known = {item[1] for item in candidates}
        candidates += [(stamp, path, 'codex', cwd, branch, None) for stamp, path, cwd, branch in codex.get(key, []) if path not in known]
        for stamp, path, provider, cwd, branch, position in sorted(candidates, key=lambda item: -item[0])[:TICKET_SESSIONS]:
            if time.monotonic() > deadline:
                status['partial'] = True
                break
            cwd = cwd or _session_cwd(path, provider)
            for at, text in _tail_reports(path, provider, key, around=position):
                excerpt = _excerpt(text, key)
                if not excerpt.strip() or excerpt in excerpts:
                    continue
                excerpts.add(excerpt)
                identity = hashlib.sha256((str(path) + at.isoformat() + key).encode()).hexdigest()[:20]
                local = at.astimezone(now.tzinfo)
                header = (f'Owner {provider.title()} work session about {key} on {local.strftime("%Y-%m-%d %H:%M")} in {_project_label(cwd)}'
                          + (f' (branch {_safe_text(branch, 120)})' if branch else '') + f'. {_CAVEAT}')
                # Canonical owner-work title (`: reported work <date>`), the shape the cited-work-report gate accepts.
                sources.append(Source('activity-' + identity, f'{key} {provider.title()} session: reported work {local.strftime("%Y-%m-%d")}',
                                      header + '\n' + excerpt, '', 'activity'))
                status['sessions'] += 1
    # The owner's saved memory notes are his own records of work on a ticket.
    try:
        from .owner_memory import relevant
        notes = memory(keys) if memory is not None else [item for key in keys for item in relevant(key, 8)]
    except (OSError, ValueError, TypeError):
        notes = []
    seen = set()
    for note in notes:
        body = note.get('body', '') if isinstance(note, dict) else ''
        for key in keys:
            if note.get('path') in seen or not _key_pattern(key).search(body):
                continue
            seen.add(note.get('path'))
            excerpt = _excerpt(body, key, TICKET_MEMORY_EXCERPT)  # Notes are dense: keep PR/comment ids with the key.
            if not excerpt.strip():
                continue
            try:
                modified = datetime.fromtimestamp(Path(note['path']).stat().st_mtime).astimezone(now.tzinfo).strftime('%Y-%m-%d')
            except (OSError, KeyError, ValueError):
                modified = 'unknown date'
            identity = hashlib.sha256(('memory' + str(note.get('path')) + key).encode()).hexdigest()[:20]
            label = f'{key} saved memory "{_safe_text(note.get("name", ""), 80)}"'
            sources.append(Source('activity-' + identity, label + (f': reported work {modified}' if modified != 'unknown date' else ''),
                                  f'Owner saved memory note about {key} (last updated {modified}); the owner\'s own record of his work.\n{excerpt}', '', 'activity'))
            status['memory_notes'] += 1
    # Local git: commits naming the keys and branches carrying them, across primary checkouts (bounded pool).
    from concurrent.futures import ThreadPoolExecutor
    from .knowledge import _git
    owners = _owner_identities()
    greps = [argument for key in keys for argument in ('--grep=' + key,)]

    def read(repo):
        try:
            log = _git(repo, 'log', '--all', '-i', *greps, '--since=' + since.strftime('%Y-%m-%d'),
                       '--format=%h%x09%ad%x09%an%x09%ae%x09%s', '--date=short', '-n', '40').decode('utf-8', 'replace')
            refs = _git(repo, 'for-each-ref', '--format=%(refname:short)', 'refs/heads', 'refs/remotes').decode('utf-8', 'replace')
            return repo, log, refs
        except (OSError, ValueError):
            return repo, None, None
    remaining = max(0.5, deadline - time.monotonic())
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix='ticket-git') as pool:
        futures = [pool.submit(read, repo) for repo in list(repositories)[:64]]
        results = []
        for future in futures:
            try:
                results.append(future.result(timeout=remaining))
            except Exception:
                status['partial'] = True
    for repo, log, refs in results:
        if log is None:
            status['partial'] = True
            continue
        name = Path(repo).name
        rows_all = [line.split('\t', 4) for line in log.splitlines() if line.count('\t') >= 4]
        for key in keys:
            commits = [row for row in rows_all if _key_pattern(key).search(row[4])]
            branches = sorted({line.strip() for line in refs.splitlines() if _key_pattern(key).search(line)})[:8]
            for owned in (True, False):
                rows = [row for row in commits if (row[2].lower() in owners or row[3].split('@', 1)[0].lower() in owners) == owned][:12]
                if not rows:
                    continue
                lines = '\n'.join(f'- {row[1]} {row[0]} {_safe_text(row[4], 200)}' + ('' if owned else f' (author {_safe_text(row[2], 60)})') for row in rows)
                identity = hashlib.sha256(('git' + str(repo) + key + str(owned)).encode()).hexdigest()[:20]
                author = 'Owner' if owned else 'Other authors\''
                title = f'{key} commits in {name}: reported work {rows[0][1]}' if owned else f'{key}: other authors\' commits in {name}'
                sources.append(Source(('activity-' if owned else 'local-git-') + identity, title,
                                      f'{author} git commits in {name} naming {key} since {since.strftime("%Y-%m-%d")}:\n{lines}', '', 'activity' if owned else 'local'))
                status['commits'] += len(rows)
            if branches:
                identity = hashlib.sha256(('branches' + str(repo) + key).encode()).hexdigest()[:20]
                sources.append(Source('local-branches-' + identity, f'{key}: branches in {name}',
                                      f'Branches in {name} carrying {key}: ' + ', '.join(_safe_text(branch, 120) for branch in branches), '', 'local'))
                status['branches'] += len(branches)
    return sources, status
