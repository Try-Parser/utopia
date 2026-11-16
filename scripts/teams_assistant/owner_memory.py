"""The owner's own saved provider memory as ranked, bounded procedure hints.

Indexes Claude Code memory files (~/.claude/projects/*/memory/*.md, not the
MEMORY.md indexes) and Codex stage-1 memories (~/.codex/memories_1.sqlite) when
present. Records are read-only, size-capped, deduplicated by name (newest wins)
and dropped when they contain credential material. Files are re-read only when
their mtime/size changes. Results are context for how the owner works, never
authority over the native hard blocks.
"""
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from . import org_profile
from .privacy import contains_sensitive_material
from . import memory_provenance as provenance
from .native_audit import _regular, NativeAuditError


MAX_FILES = 2000
MAX_FILE_BYTES = 64 * 1024
MAX_BODY_CHARS = 4096
MAX_DESCRIPTION_CHARS = 400
MAX_CODEX_ROWS = 500
MAX_LIMIT = 20
_STOP = frozenset('the and for with that this from into onto your our his her its are was were has have had not but you can could would '
                  'should will please paki what when where which who how why then than them they there here about also just only '
                  'make makes made need needs want wants some any all one two get got let'.split())
_WORD = re.compile(r'[a-z0-9]+')
MAX_TAINTED = 5000
MAX_CODEX_SCAN = 5000
MAX_CODEX_ROW_BYTES = 256 * 1024
MAX_CODEX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_CODEX_ID_BYTES = 512
CODEX_BUSY_SECONDS = .25
CODEX_SNAPSHOT_SECONDS = 2
_cache = {}
_cache_lock = threading.Lock()


def default_taint_file():
    """Per-user list of memory files a native run changed; shared by the native prompt and the broker tool."""
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'Utopia' / 'teams-assistant' / 'native-tainted-memory.json'


def _digest(path):
    with open(path, 'rb') as handle:
        raw = handle.read(4 * MAX_FILE_BYTES + 1)
    return hashlib.sha256(raw).hexdigest() if len(raw) <= 4 * MAX_FILE_BYTES else '*'


def tainted(taint_file=None):
    """Exact exclusions plus sticky fail-closed provider/global markers."""
    path = Path(taint_file) if taint_file is not None else default_taint_file()
    return provenance.exclusions(path)


def taint(paths, taint_file=None):
    """Mark the current content of these memory files as written by a native run (never injected again)."""
    target = Path(taint_file) if taint_file is not None else default_taint_file()
    additions = []
    for path in paths:
        try:
            additions.append((os.path.normcase(str(Path(path))), _digest(path), 'claude:*'))
        except OSError:
            additions.append((os.path.normcase(str(Path(path))), '*', 'claude:*'))
    provenance.append(target, additions)


def _claude_roots():
    return [Path.home() / '.claude' / 'projects']


def _codex_database():
    return Path.home() / '.codex' / 'memories_1.sqlite'


def _tokens(text):
    return {word for word in _WORD.findall(text.lower()) if len(word) >= 3 and word not in _STOP}


def _frontmatter(text):
    """Simple `key: value` frontmatter; nested or multi-line values are ignored."""
    if not text.startswith('---'):
        return {}, text
    end = text.find('\n---', 3)
    if end < 0:
        return {}, text
    fields = {}
    for line in text[3:end].splitlines():
        match = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_-]*):\s*(.*?)\s*', line)
        if match and match[2]:
            fields[match[1].lower()] = match[2].strip('\'"')
    return fields, text[end + 4:].lstrip('\r\n-').lstrip()


def _record(path, info):
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(MAX_FILE_BYTES)
        text = raw.decode('utf-8', 'replace').replace('\r\n', '\n')
    except OSError:
        return None
    fields, body = _frontmatter(text)
    name = (fields.get('name') or path.stem)[:200]
    description = fields.get('description', '')[:MAX_DESCRIPTION_CHARS]
    try:
        digest = _digest(path) if info.st_size <= 4 * MAX_FILE_BYTES else '*'
    except OSError:
        return None
    record = {'name': name, 'description': description, 'body': body.strip()[:MAX_BODY_CHARS], 'path': str(path),
              'mtime': info.st_mtime, 'sha256': digest}
    if contains_sensitive_material(record['name'] + '\n' + record['description'] + '\n' + record['body']):
        return None
    record['_terms'] = (_tokens(name + ' ' + path.stem.replace('_', ' ').replace('-', ' ')), _tokens(description), _tokens(record['body']))
    return record


def secret_files(roots=None):
    """Saved-memory files whose text contains credentials or other sensitive material (never readable by a run)."""
    found = []
    for root in roots or _claude_roots():
        try:
            files = sorted(root.glob('*/memory/*.md'))[:MAX_FILES]
        except OSError:
            continue
        for path in files:
            try:
                with open(path, 'rb') as handle:
                    text = handle.read(MAX_FILE_BYTES).decode('utf-8', 'replace')
            except OSError:
                continue
            if contains_sensitive_material(text):
                found.append(path)
    return found


def _claude_records(roots):
    records, seen = [], 0
    for root in roots:
        try:
            folders = sorted(root.glob('*/memory'))
        except OSError:
            continue
        for folder in folders:
            try:
                files = sorted(folder.glob('*.md'))
            except OSError:
                continue
            for path in files:
                if path.name.upper() == 'MEMORY.MD' or path.is_symlink():
                    continue
                seen += 1
                if seen > MAX_FILES:
                    return records
                try:
                    info = path.stat()
                except OSError:
                    continue
                key = (str(path), info.st_mtime_ns, info.st_size)
                with _cache_lock:
                    cached = _cache.get(str(path))
                if cached is None or cached[0] != key:
                    cached = (key, _record(path, info))
                    with _cache_lock:
                        _cache[str(path)] = cached
                if cached[1] is not None:
                    records.append(cached[1])
    return records


def _codex_record(database, scope, row):
    thread, slug, memory, summary, updated = row
    if (not isinstance(thread, str) or not thread or len(thread.encode('utf-8')) > MAX_CODEX_ID_BYTES
            or any(value is not None and not isinstance(value, str) for value in (slug, memory, summary))
            or updated is not None and (type(updated) not in (int, float) or not math.isfinite(updated))):
        raise ValueError('Codex memory row is invalid.')
    slug, memory, summary, updated = slug or '', memory or '', summary or '', float(updated or 0)
    wire = json.dumps([thread, slug, memory, summary, updated], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(wire) > MAX_CODEX_ROW_BYTES:raise ValueError('Codex memory row exceeded its bound.')
    name = (slug or 'codex-' + thread[:24])[:200]
    record = {'name': name, 'description': summary[:MAX_DESCRIPTION_CHARS], 'body': memory[:MAX_BODY_CHARS],
              'path': provenance.row_key(scope, thread), 'mtime': updated, 'sha256': hashlib.sha256(wire).hexdigest(),
              '_namespace': scope, '_legacy_path': str(database) + '#' + thread[:64],
              '_legacy_sha256': hashlib.sha256((memory[:MAX_BODY_CHARS] + '\0' + summary[:MAX_DESCRIPTION_CHARS]).encode('utf-8', 'replace')).hexdigest()}
    record['_terms'] = (_tokens(name.replace('-', ' ')), _tokens(record['description']), _tokens(record['body']))
    return record, len(wire), bool(memory or summary)


def codex_snapshot(database, *, include_records=False):
    """One bounded WAL-aware read; persisted evidence contains only row IDs/digests."""
    database = Path(database).absolute()
    scope = provenance.namespace(database)
    evidence = {'namespace': scope, 'status': 'incomplete', 'rows': {}}
    started = time.monotonic()
    try:
        for path in (database, *(Path(str(database) + suffix) for suffix in ('-wal', '-shm', '-journal'))):
            _regular(path)
        if not database.exists():
            if any(Path(str(database) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):raise ValueError
            return {**evidence, 'status': 'absent', **({'records': []} if include_records else {})}
        identity = database.stat()
        fingerprints, records, used = {}, [], 0
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=CODEX_BUSY_SECONDS)) as db:
            db.execute('PRAGMA query_only=ON')
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_CODEX_ROW_BYTES + 1024)
            db.set_progress_handler(lambda: int(time.monotonic() - started >= CODEX_SNAPSHOT_SECONDS), 100)
            db.execute('BEGIN')
            cursor = db.execute('SELECT thread_id,rollout_slug,raw_memory,rollout_summary,source_updated_at FROM stage1_outputs LIMIT ?',
                                (MAX_CODEX_SCAN + 1,))
            for number, row in enumerate(cursor, 1):
                if number > MAX_CODEX_SCAN or time.monotonic() - started >= CODEX_SNAPSHOT_SECONDS:raise ValueError
                record, size, nonempty = _codex_record(database, scope, row)
                used += size
                if used > MAX_CODEX_TOTAL_BYTES or record['path'] in fingerprints:raise ValueError
                fingerprints[record['path']] = record['sha256']
                if nonempty and not contains_sensitive_material(record['name'] + '\n' + record['description'] + '\n' + record['body']):
                    records.append(record)
        for path in (database, *(Path(str(database) + suffix) for suffix in ('-wal', '-shm', '-journal'))):_regular(path)
        after = database.stat()
        if ((identity.st_dev, identity.st_ino) != (after.st_dev, after.st_ino)
                or time.monotonic() - started >= CODEX_SNAPSHOT_SECONDS):raise ValueError
        evidence = {**evidence, 'status': 'complete', 'rows': fingerprints}
        if include_records:evidence['records'] = sorted(records, key=lambda item: item['mtime'], reverse=True)
        return evidence
    except (sqlite3.Error, OSError, ValueError, TypeError, UnicodeError, NativeAuditError):
        return {**evidence, **({'records': []} if include_records else {})}


def _codex_records(database, *, full_scan=False):
    records = codex_snapshot(database, include_records=True)['records'] if database is not None else []
    return records if full_scan else records[:MAX_CODEX_ROWS]


def begin_codex_capture(before, taint_file=None):
    return provenance.begin(Path(taint_file) if taint_file is not None else default_taint_file(), before)


def finish_codex_capture(before, after, token, taint_file=None):
    return provenance.finish(Path(taint_file) if taint_file is not None else default_taint_file(), before, after, token)


def _matches(query_terms, document_terms):
    """Exact terms, plus prefix matches of 4+ letters (retro → retrospective, fill → filling)."""
    found = 0
    for term in query_terms:
        if term in document_terms or len(term) >= 4 and any(word.startswith(term) or len(word) >= 4 and term.startswith(word)
                                                            for word in document_terms):
            found += 1
    return found


def relevant(query, limit=5, *, roots=None, codex_database=None, taint_file=None, before=None):
    """Top owner memories for the query as [{'name','description','body','path'}], best first.

    Memory whose current content a native run wrote (the taint list), or modified at/after `before`
    (a run start time), is never returned: a coworker-triggered run cannot plant its own procedures.
    """
    if not isinstance(query, str) or not query.strip() or type(limit) is not int or limit < 1:
        return []
    terms = _tokens(query[:4000])
    if not terms:
        return []
    records = _claude_records(_claude_roots() if roots is None else [Path(root) for root in roots])
    records += _codex_records(_codex_database() if codex_database is None and roots is None else codex_database, full_scan=True)
    records = _filtered(records, taint_file, before)
    newest = {}
    for record in records:
        current = newest.get(record['name'].casefold())
        if current is None or record['mtime'] > current['mtime']:
            newest[record['name'].casefold()] = record
    ranked = []
    for record in newest.values():
        name_terms, description_terms, body_terms = record['_terms']
        named, described, mentioned = (_matches(terms, name_terms), _matches(terms, description_terms), _matches(terms, body_terms))
        if not (named or described or mentioned):
            continue
        # Coverage of distinct query terms dominates; name and description outrank body mentions.
        covered = _matches(terms, name_terms | description_terms | body_terms)
        ranked.append(((covered, 3 * named + 2 * described + mentioned, record['mtime']), record))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [{key: record[key] for key in ('name', 'description', 'body', 'path')} for _, record in ranked[:min(limit, MAX_LIMIT)]]


# Operational procedures (sign-in, OTP, SSO, reconnects, MCP, staging e2e, browser) apply to every run,
# whatever the question: a blocked login is only a blocker when the owner's saved procedure cannot be followed.
OPERATIONAL_TERMS = re.compile(r'(?<![a-z])(?:auth|authori[sz]\w*|log-?in|otp|sso|sign-?in|re-?connect\w*|disconnect\w*|mcp|oauth|e2e|'
                               r'outlook|chrome|tabs?|staging)(?![a-z])', re.I)
OPERATIONAL_BYTES = 8 * 1024
OPERATIONAL_BODY = 700
OPERATIONAL_DESCRIPTION = 300
# Sign-in, OTP and reconnect steps outrank context notes (staging, browser) when the budget is tight.
_PRIMARY_TERMS = re.compile(r'auth|log-?in|otp|sso|sign-?in|connect|oauth|e2e|recipe|journey', re.I)


def _filtered(records, taint_file, before):
    target = Path(taint_file) if taint_file is not None else default_taint_file()
    try:evidence = provenance.policy(target)
    except OSError:return []
    selected = [record for record in records
            if provenance.allowed(target, record, evidence=evidence)
            and record['sha256'] != '*' and (before is None or record['mtime'] < before)]
    codex = sorted((record for record in selected if record.get('_namespace', '').startswith('codex-db:')),
                   key=lambda record: record['mtime'], reverse=True)[:MAX_CODEX_ROWS]
    identities = {record['path'] for record in codex}
    return [record for record in selected if not record.get('_namespace', '').startswith('codex-db:') or record['path'] in identities]


def operational(*, roots=None, codex_database=None, taint_file=None, before=None, budget=OPERATIONAL_BYTES):
    """The owner's saved auth/login/OTP/SSO/reconnect/MCP/staging/browser procedures, independent of the question.

    Selected by keywords in the note's name, file name and description; most keyword hits first, then newest.
    Same taint and freshness filters as relevant(); bodies trimmed so the whole set stays within `budget` bytes.
    """
    if type(budget) is not int or budget < 1:
        return []
    records = _claude_records(_claude_roots() if roots is None else [Path(root) for root in roots])
    records += _codex_records(_codex_database() if codex_database is None and roots is None else codex_database, full_scan=True)
    records = _filtered(records, taint_file, before)
    newest = {}
    for record in records:
        current = newest.get(record['name'].casefold())
        if current is None or record['mtime'] > current['mtime']:
            newest[record['name'].casefold()] = record
    # The owner's core reconnect/sign-in procedures (organization.memory.operational_procedures): always first when present.
    pinned_names = org_profile.active().operational_procedures
    scored = []
    for record in newest.values():
        label = record['name'] + ' ' + Path(record['path']).stem.replace('-', ' ').replace('_', ' ') + ' ' + record['description']
        terms = set(match.lower() for match in OPERATIONAL_TERMS.findall(label))
        if terms or Path(record['path']).stem in pinned_names:
            weight = sum(2 if _PRIMARY_TERMS.search(term) else 1 for term in terms) + (1 if _PRIMARY_TERMS.search(label) else 0)
            scored.append(((weight, record['mtime']), record))
    pinned = {name: rank for rank, name in enumerate(pinned_names)}
    scored.sort(key=lambda item: item[0], reverse=True)
    scored.sort(key=lambda item: pinned.get(Path(item[1]['path']).stem, len(pinned)))
    result = []
    for _, record in scored:
        body = record['body'][:OPERATIONAL_BODY]
        description = record['description'][:OPERATIONAL_DESCRIPTION]
        item = {'name': record['name'], 'description': description, 'body': body, 'path': record['path']}
        if len(json.dumps(result + [item], ensure_ascii=False).encode('utf-8')) > min(budget, OPERATIONAL_BYTES):
            continue
        result.append(item)
    return result
