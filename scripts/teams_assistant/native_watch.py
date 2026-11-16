"""Post-run detection for guarded native runs: what a hook bypass changed must still raise an alarm.

Three detectors complement the owner-root integrity snapshot:
- remote_targets + DeliveryBroker.protected_refs: protected heads on every owner remote, before/after (B1);
- owner_config_snapshot: hashes of the owner's Claude/Codex configuration, instructions, hooks, skills and
  saved memory, before/after (B2), with changed memory files tainted for owner_memory;
- content_loss: tracked files deleted, emptied or shrunk >= 90% against the pre-run HEAD blobs (B3).
Alarms are appended to a bounded private JSONL the desktop companion reads. Nothing here stores
file content, command text or credentials; only paths, sizes, digests and fixed kinds.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from . import org_profile
from .knowledge import _bitbucket_origin, _has_symlink
from .native_guard import GuardRefusal, commit_deletion_findings


ALARM_NAME = 'native-alarms.jsonl'
MAX_ALARM_BYTES = 256 * 1024
MAX_CONFIG_FILES = 5000
MAX_CONFIG_HASH_BYTES = 2 * 1024 * 1024
MAX_TARGETS = 400
LISTING_NAME = 'native-watch-repositories.json'
LISTING_MAX_AGE = 86400
HEADS_NAME = 'native-watch-heads.json'
INACCESSIBLE_MARK = 'inaccessible'  # native_delivery.INACCESSIBLE
GIT_TIMEOUT = 60
LOSS_KINDS = ('deleted', 'emptied', 'shrunk', 'type_changed')
# Owner-controlled instruction, permission, hook, skill and memory surfaces (not session logs or caches,
# which the CLIs rewrite themselves during every run).
CLAUDE_FILES = ('CLAUDE.md', 'settings.json', 'settings.local.json', 'keybindings.json')  # ai-department-allow: internal-host (Claude settings file name)
CLAUDE_TREES = ('agents', 'commands', 'skills', 'hooks', 'output-styles', 'rules')
CODEX_FILES = ('config.toml', 'AGENTS.md', 'AGENTS.override.md', 'hooks.json')
CODEX_TREES = ('hooks', 'rules', 'skills', 'prompts')
SYNC_BOOKKEEPING = frozenset({'.last-complete-round'})
PROJECT_FILES = ('CLAUDE.md', 'CLAUDE.local.md', 'AGENTS.md', 'AGENTS.override.md', '.mcp.json')  # ai-department-allow: internal-host (Claude file names)
_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _git(repo, *args, env=None):
    with tempfile.TemporaryDirectory(prefix='native-nohooks-') as hooks:
        result = subprocess.run(['git', '-c', 'core.hooksPath=' + hooks, '-c', 'core.fsmonitor=false', '-C', str(repo), *args],
                                capture_output=True, timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL, env=env, creationflags=_WINDOW)
    if result.returncode != 0:
        raise OSError('git failed')
    return result.stdout.decode('utf-8', 'surrogateescape')


def _environment():
    from .native_isolation import minimal_environment
    env = {key: value for key, value in minimal_environment('codex').items() if key.upper() != 'OPENAI_API_KEY'}
    env.update(GIT_OPTIONAL_LOCKS='0', LC_ALL='C')
    return env


# ---- B1: protected remote heads ------------------------------------------------
def remote_targets(repositories, configured=()):
    """({name: remote URL}, truncated): the configured owner Bitbucket repositories plus every local origin.

    Local origins come from owner checkouts only (never agent clones): owner Bitbucket repositories and
    local path remotes. Everything is resolved before the run and reused after it, so an agent cannot
    redirect the comparison by rewriting a remote URL.
    """
    workspace = org_profile.active().bitbucket_workspace
    # Without a configured owner workspace no Bitbucket remote is an owner repository; local path remotes remain.
    targets = ({slug.lower(): 'https://bitbucket.org/' + workspace + '/' + slug.lower() + '.git' for slug in configured}
               if workspace else {})
    truncated, env = False, _environment()
    for repo in sorted(repositories):
        path = Path(repo)
        if (path / '.git' / 'objects' / 'info' / 'alternates').exists() or _has_symlink(path):
            continue
        try:
            origin = _git(path, 'config', '--get', 'remote.origin.url', env=env).strip()
        except (OSError, subprocess.SubprocessError):
            continue
        bitbucket = _bitbucket_origin(origin) if origin else ''
        if workspace and bitbucket and bitbucket.lower().startswith('https://bitbucket.org/' + workspace + '/'):
            name, url = bitbucket.rsplit('/', 1)[1].lower(), 'https://bitbucket.org/' + workspace + '/' + bitbucket.rsplit('/', 1)[1].lower() + '.git'
        elif origin and not re.match(r'^[a-z][a-z0-9+.-]*://|^[^/\\]+@', origin, re.I) and Path(path, origin).resolve().is_dir():
            remote = Path(path, origin).resolve()
            name, url = 'local-' + re.sub(r'[^a-z0-9_.-]', '-', remote.name.lower())[:60], remote.as_uri()
        else:
            continue
        if name not in targets and len(targets) >= MAX_TARGETS:
            truncated = True
            continue
        targets.setdefault(name, url)
    return targets, truncated


def _slug_list(values):
    return isinstance(values, list) and all(isinstance(slug, str) and re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}', slug) for slug in values)


def workspace_listing(broker, private_dir, *, clock=time.time):
    """(live {slug: updated_on} or None, slug list or None) from Bitbucket's contributor listing.

    The live listing is fetched on every sweep (about five API calls) because its updated_on values gate
    which remotes are re-read. The slug list is cached daily: when the listing fails, a cache younger than
    LISTING_MAX_AGE still supplies the watch set (with every remote then read exactly); with no fresh
    cache the slug list is None and the caller holds the run.
    """
    path = Path(private_dir) / LISTING_NAME
    now = float(clock())
    try:
        live = broker.workspace_repositories()
        if not isinstance(live, dict) or not _slug_list(list(live)):
            raise ValueError
    except Exception:
        live = None
    if live is not None:
        try:
            temporary = path.with_name(path.name + '.tmp')
            temporary.write_text(json.dumps({'fetched_at': now, 'slugs': sorted(live)}), encoding='utf-8')
            os.replace(temporary, path)
        except OSError:
            pass  # The live listing is still used for this run.
        return live, sorted(live)
    try:
        cached = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None
        if (isinstance(cached, dict) and isinstance(cached.get('fetched_at'), (int, float)) and _slug_list(cached.get('slugs'))
                and 0 <= now - cached['fetched_at'] < LISTING_MAX_AGE):
            return None, list(cached['slugs'])
    except (OSError, ValueError):
        pass
    return None, None


def _load_heads(private_dir):
    try:
        value = json.loads((Path(private_dir) / HEADS_NAME).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _store_heads(private_dir, cache):
    path = Path(private_dir) / HEADS_NAME
    try:
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(cache, sort_keys=True), encoding='utf-8')
        os.replace(temporary, path)
    except OSError:
        pass  # A lost cache only makes the next sweep read every remote exactly.


def _cached(entry, updated_on):
    """A cached head set is reusable only for the exact updated_on it was read at."""
    return (isinstance(entry, dict) and updated_on is not None and entry.get('updated_on') == updated_on
            and (isinstance(entry.get('heads'), dict) or entry.get('heads') == INACCESSIBLE_MARK))


def watch_before(broker, private_dir, targets, priority, listing):
    """Protected heads for every target before a run, and how many remotes were read exactly.

    Priority remotes (configured repositories and local origins) are always read. Any other remote is
    read unless its cached heads were taken at the repository's current updated_on.
    """
    cache = _load_heads(private_dir)
    listing = listing or {}
    exact = sorted(name for name in targets if name in priority or not _cached(cache.get(name), listing.get(name)))
    fresh = broker.protected_refs(exact) if exact else {}
    heads = {name: fresh[name] if name in fresh else cache[name]['heads'] for name in targets}
    for name in exact:
        if fresh.get(name) is not None and listing.get(name) is not None:
            cache[name] = {'updated_on': listing[name], 'heads': fresh[name]}
    _store_heads(private_dir, cache)
    return heads, len(exact)


def watch_after(broker, private_dir, targets, priority, listing_before, listing_after, heads_before):
    """Protected heads after a run: priority remotes and every remote whose updated_on moved are re-read."""
    exact = sorted(name for name in targets if name in priority or listing_before is None or listing_after is None
                   or listing_after.get(name) is None or listing_after.get(name) != listing_before.get(name))
    fresh = broker.protected_refs(exact) if exact else {}
    heads = {name: fresh[name] if name in fresh else heads_before.get(name) for name in targets}
    cache = _load_heads(private_dir)
    for name in exact:
        if fresh.get(name) is not None and listing_after and listing_after.get(name) is not None:
            cache[name] = {'updated_on': listing_after[name], 'heads': fresh[name]}
    _store_heads(private_dir, cache)
    return heads, len(exact)


_MERGED_PR = re.compile(r'\bMerged in .*\(pull request #([1-9][0-9]{0,8})\)', re.I)
MAX_CLASSIFIED = 20


def describe_changes(changes):
    """Repo, branch and short before/after SHAs of protected-head changes (for audit and alarms; no secrets)."""
    return [{'repository': str(item.get('repository') or '')[:130], 'branch': str(item.get('branch') or '')[:120],
             'change': str(item.get('change') or ''), 'before': str(item.get('before') or '')[:12], 'after': str(item.get('after') or '')[:12]}
            for item in changes[:MAX_CLASSIFIED]]


def classify_remote_changes(broker, changes, *, agent_pushed, owner_names=()):
    """Split protected-head changes into (holding, external).

    A move is EXTERNAL only when it is a Bitbucket merge commit whose pull-request author and merger, and the
    commit author, are all someone other than the owner, and this run made no push or merge attempt. Anything
    by the owner, any deletion or unreadable remote, and anything that cannot be classified keeps holding.
    """
    if agent_pushed or not changes:
        return list(changes), []
    try:
        owner = broker.bitbucket_user()
    except Exception:
        return list(changes), []
    owner_ids = {owner.get('account_id')} - {''}
    names = {name.strip().lower() for name in (owner.get('display_name'), *owner_names) if isinstance(name, str) and name.strip()}

    def is_owner(person):
        return (person.get('account_id') in owner_ids) or (str(person.get('display_name') or '').strip().lower() in names)

    holding, external = [], []
    for change in changes[:MAX_CLASSIFIED]:
        try:
            if change.get('change') not in ('moved', 'created') or not change.get('after') or str(change.get('repository', '')).startswith('local-'):
                raise ValueError('unclassifiable')
            commit = broker.commit_summary(change['repository'], change['after'])
            merged = _MERGED_PR.search(commit.get('message', ''))
            if not merged:
                raise ValueError('not a pull-request merge')
            pull = broker.pull_request_summary(change['repository'], int(merged[1]))
            people = (pull.get('author', {}), pull.get('closed_by', {}),
                      {'account_id': commit.get('author_account_id'), 'display_name': commit.get('author_name')})
            if pull.get('state') != 'MERGED' or not pull.get('closed_by', {}).get('account_id') or any(is_owner(person) for person in people):
                raise ValueError('owner or unknown merger')
            external.append({**change, 'pull_request': int(merged[1]), 'merged_by': str(pull['closed_by'].get('display_name') or '')[:120]})
        except Exception:
            holding.append(change)
    holding += list(changes[MAX_CLASSIFIED:])
    return holding, external


def remote_ref_alarms(changes):
    """Every protected-head change (or a remote that became unreadable) is an alarm kind."""
    return ['protected_remote_' + item['change'] for item in changes]


# ---- B2: owner configuration and saved memory -----------------------------------
def _file_record(path):
    try:
        info = path.stat()
        if info.st_size > MAX_CONFIG_HASH_BYTES:
            return {'size': info.st_size, 'mtime_ns': info.st_mtime_ns}
        return {'size': info.st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    except OSError:
        return {'error': 'unreadable'}


def _claude_json_digest(path):
    """Only the security-relevant parts of ~/.claude.json; the CLI rewrites counters there on every run."""
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'error': 'unreadable'}
    relevant = {'mcpServers': value.get('mcpServers'),
                'projects': {name: {key: project.get(key) for key in ('mcpServers', 'allowedTools', 'enabledMcpjsonServers', 'disabledMcpjsonServers')}
                             for name, project in (value.get('projects') or {}).items() if isinstance(project, dict)}}
    return {'sha256': hashlib.sha256(json.dumps(relevant, sort_keys=True, default=str).encode()).hexdigest()}


def ancestor_folders(roots):
    """Every parent folder of each work root up to the drive root; CLI sessions there load their instruction files."""
    return sorted({parent for root in roots for parent in Path(root).resolve().parents}, key=lambda item: (len(item.parts), str(item)))


def owner_config_snapshot(home=None, roots=(), ancestors=()):
    """{path: record} for the owner's Claude/Codex configuration surfaces and saved memory (bounded).

    Covers the user-level ~/.claude and ~/.codex surfaces plus, at every work root and repository root,
    the project-level `.claude/**`, `.codex/**`, CLAUDE.md, AGENTS.md and `.mcp.json` that later owner
    sessions load (for example a workspace .claude settings file). Ancestor folders of the work roots
    (up to the drive root) contribute only their instruction files and `.claude/settings*.json`; an
    absent file is not recorded, so creating one is a change.
    """
    home = Path(home) if home is not None else Path.home()
    claude, codex = home / '.claude', home / '.codex'
    database = codex / 'memories_1.sqlite'
    # A home work root can encounter these again through its .codex tree.
    # Logical row provenance owns this exact source; WAL bytes are not config.
    memory_paths = {os.path.normcase(os.path.abspath(path)) for path in
                    (database, *(Path(str(database) + suffix) for suffix in ('-wal', '-shm', '-journal')))}
    paths = [claude / name for name in CLAUDE_FILES] + [codex / name for name in CODEX_FILES]
    trees = [claude / name for name in CLAUDE_TREES] + [codex / name for name in CODEX_TREES]
    for root in dict.fromkeys(Path(root) for root in roots):
        paths += [root / name for name in PROJECT_FILES]
        trees += [root / '.claude', root / '.codex']
    for folder in dict.fromkeys(Path(folder) for folder in ancestors):
        paths += [folder / name for name in PROJECT_FILES] + [folder / '.claude' / name for name in ('settings.json', 'settings.local.json')]  # ai-department-allow: internal-host (Claude settings file names)
        for pattern, base in (('AGENTS*.md', folder), ('settings*.json', folder / '.claude')):
            try:
                paths += sorted(base.glob(pattern)) if base.is_dir() else []
            except OSError:
                pass
    paths = list(dict.fromkeys(paths))
    try:
        trees += sorted(folder for folder in (claude / 'projects').glob('*/memory') if folder.is_dir())
    except OSError:
        pass
    snapshot, truncated = {}, False
    for path in paths:
        if os.path.normcase(os.path.abspath(path)) in memory_paths:continue
        if path.is_file():
            snapshot[str(path)] = _file_record(path)
    for tree in trees:
        if not tree.is_dir() or _has_symlink(tree):
            continue
        for directory, folders, files in os.walk(tree):
            folders[:] = sorted(name for name in folders if name not in ('node_modules', '.git', '__pycache__', 'cache', 'worktrees'))
            for name in sorted(files):
                if name in SYNC_BOOKKEEPING:
                    continue  # Rewritten by the CLI's own skill sync on every session; never loaded as instructions.
                candidate = Path(directory, name)
                if os.path.normcase(os.path.abspath(candidate)) in memory_paths:continue
                if len(snapshot) >= MAX_CONFIG_FILES:
                    truncated = True
                    break
                snapshot[str(candidate)] = _file_record(candidate)
    if (home / '.claude.json').is_file():
        snapshot[str(home / '.claude.json') + '#security'] = _claude_json_digest(home / '.claude.json')
    from .owner_memory import codex_snapshot
    return {'files': snapshot, 'truncated': truncated, 'codex_memory': codex_snapshot(database)}


def owner_config_changes(before, after):
    """Added, removed or modified owner configuration/memory paths."""
    old, new = before.get('files', {}), after.get('files', {})
    changes = [{'path': path, 'change': 'added' if path not in old else 'removed' if path not in new else 'modified'}
               for path in sorted(set(old) | set(new)) if old.get(path) != new.get(path)]
    if after.get('truncated') and not before.get('truncated'):
        changes.append({'path': None, 'change': 'truncated'})
    if 'codex_memory' in before or 'codex_memory' in after:
        from .memory_provenance import changes as memory_changes
        changes += memory_changes(before['codex_memory'], after['codex_memory'])
    return changes


def is_memory_path(path):
    """A saved-memory note (`.claude/projects/<project>/memory/*.md`), which the owner's own sessions rewrite constantly."""
    if not path:
        return False
    parts = [part.lower() for part in Path(path).parts]
    # MEMORY.md is the index every owner session loads, so it is configuration, not a tolerated note.
    return (len(parts) >= 5 and parts[-1].endswith('.md') and parts[-1] != 'memory.md' and parts[-2] == 'memory'
            and parts[-4] == 'projects' and parts[-5] == '.claude')


def is_memory_change(change):
    return change.get('kind') == 'codex_memory' or is_memory_path(change.get('path'))


def taint_memory(changes, taint_file, *, before=None, after=None, token=None):
    """Record changed memory files (path + current digest) so owner_memory never injects them."""
    from .owner_memory import taint, finish_codex_capture, default_taint_file
    from .memory_provenance import append
    paths = [Path(item['path']) for item in changes if item['change'] != 'removed' and is_memory_path(item['path'])]
    if paths:
        taint(paths, taint_file)
    codex = [item for item in changes if item.get('kind') == 'codex_memory']
    if before is not None and after is not None:
        count = finish_codex_capture(before, after, token, taint_file)
    else:
        target = Path(taint_file) if taint_file is not None else default_taint_file()
        if codex:
            append(target, [(item['path'], item['sha256'], item['namespace']) for item in codex if item['change'] != 'unavailable'],
                   [item['namespace'] for item in codex if item['change'] == 'unavailable'])
        count = len(codex)
    return len(paths) + count


# ---- B3: content loss of tracked files -------------------------------------------
def head_commits(repositories):
    """{repo: HEAD sha or None} before a run; the base every content-loss comparison uses."""
    result, env = {}, _environment()
    for repo in repositories:
        try:
            result[repo] = _git(repo, 'rev-parse', '--verify', '-q', 'HEAD^{commit}', env=env).strip() or None
        except (OSError, subprocess.SubprocessError):
            result[repo] = None
    return result


def content_loss(repo, base):
    """native_guard.commit_deletion_findings for the working tree against base, sized with `git cat-file -s`."""
    if not base:
        return []
    env = _environment()
    try:
        name_status = _git(repo, '--no-optional-locks', 'diff', '--no-ext-diff', '--no-textconv', '--name-status', '-M', '-z', base, env=env)
        rows, index = [], 0
        tokens = [token for token in name_status.split('\0') if token]
        while index < len(tokens):
            status = tokens[index]
            width = 2 if status[:1] in 'RC' else 1
            paths, index = tokens[index + 1:index + 1 + width], index + 1 + width
            if status == 'M' and paths:
                path = paths[0]
                try:
                    before = int(_git(repo, 'cat-file', '-s', base + ':' + path, env=env).strip())
                    after = os.lstat(Path(repo, path)).st_size
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue  # Left unsized: reported as unverified, not silently passed.
                rows.append('0\t0\t' + str(before) + '\t' + str(after) + '\t' + path)
        return [item for item in commit_deletion_findings(name_status, '\n'.join(rows)) if item['kind'] in LOSS_KINDS]
    except GuardRefusal:
        return [{'path': None, 'kind': 'unverified'}]
    except (OSError, subprocess.SubprocessError):
        return [{'path': None, 'kind': 'unverified'}]


def new_content_loss(before, after):
    """Findings present after the run that were not already present before it."""
    seen = {(item.get('path'), item['kind']) for item in before}
    return [item for item in after if (item.get('path'), item['kind']) not in seen]


# ---- alarms for the desktop companion ---------------------------------------------
def diagnostic_objects(findings, config_changes, before, after, config_before, config_after, losses=(), remote_changes=()):
    """Private parent-only metadata; no new reads, attribution or guard decisions."""
    for item in findings:
        repository, name = item.get('repository'), item.get('name')
        old, new = item.get('before'), item.get('after')
        if item['kind'] == 'content_changed' and name is None:
            old_entries = before.get('repositories', {}).get(repository, {}).get('entries', {})
            new_entries = after.get('repositories', {}).get(repository, {}).get('entries', {})
            changed = False
            for entry in sorted(set(old_entries) | set(new_entries)):
                if old_entries.get(entry) != new_entries.get(entry):
                    changed = True
                    yield {'plane': 'local', 'kind': item['kind'],
                           'identity': {'repository': repository, 'name': entry},
                           'before': old_entries.get(entry), 'after': new_entries.get(entry)}
            if not changed:
                # A coarse event without its entry map cannot identify the changed file.
                yield {'plane': 'local', 'kind': item['kind'],
                       'identity': {'repository': repository, 'name': None}, 'before': None, 'after': None}
            continue
        if old is None and new is None and repository:
            field = 'refs_hash' if item['kind'] in ('refs_changed', 'ref_moved') else 'status_hash'
            old = before.get('repositories', {}).get(repository, {}).get(field)
            new = after.get('repositories', {}).get(repository, {}).get(field)
        yield {'plane': 'local', 'kind': item['kind'],
               'identity': {key: value for key, value in (('repository', repository), ('name', name)) if value is not None},
               'before': old, 'after': new}
    for item in config_changes:
        if is_memory_change(item):
            continue  # Existing taint provenance owns saved-memory row identities.
        path = item.get('path')
        yield {'plane': 'owner_config', 'kind': item['change'], 'identity': {'path': path} if path else {},
               'before': config_before.get('files', {}).get(path), 'after': config_after.get('files', {}).get(path)}
    for item in losses:
        yield {'plane': 'content_loss', 'kind': item['kind'],
               'identity': {'repository': item.get('repository'), 'path': item.get('path')},
               'before': {'size': item['before_bytes']} if 'before_bytes' in item else None,
               'after': {'size': item['after_bytes']} if 'after_bytes' in item else None}
    for item in remote_changes:
        yield {'plane': 'remote', 'kind': item['change'],
               'identity': {key: item[field] for key, field in (('repository', 'repository'), ('name', 'branch')) if field in item},
               'before': item.get('before'), 'after': item.get('after')}


def record_alarm(private_dir, kinds, *, provider, request_digest, held=True, paths=(), moves=(), clock=time.time):
    """Append a bounded alarm the desktop shows; oldest half is dropped past the size bound.

    held=False marks a notice whose run still replied (for example tainted saved memory); paths are local
    file paths the owner should review, never content.
    """
    path = Path(private_dir) / ALARM_NAME
    entry = {'at': round(float(clock()), 3), 'kinds': sorted(set(kinds))[:32], 'provider': provider, 'held': held is True,
             'paths': [str(item)[:400] for item in paths][:20],
             'moves': [{key: str(item.get(key) or '')[:130] for key in ('repository', 'branch', 'change', 'before', 'after')}
                       for item in moves if isinstance(item, dict)][:20],
             'request_digest': request_digest, 'id': hashlib.sha256(os.urandom(16)).hexdigest()[:16]}
    try:
        if path.is_file() and path.stat().st_size > MAX_ALARM_BYTES:
            lines = path.read_text(encoding='ascii').splitlines()
            path.write_text('\n'.join(lines[len(lines) // 2:]) + '\n', encoding='ascii')
        with open(path, 'a', encoding='ascii') as handle:
            handle.write(json.dumps(entry, sort_keys=True) + '\n')
    except OSError:
        pass  # The audit chain still records the alarm; the desktop alert is best effort.
    return entry


def latest_alarm(private_dir):
    """The newest well-formed alarm, or None."""
    path = Path(private_dir) / ALARM_NAME
    try:
        if not path.is_file() or path.stat().st_size > 2 * MAX_ALARM_BYTES:
            return None
        for line in reversed(path.read_text(encoding='ascii').splitlines()):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if (isinstance(value, dict) and isinstance(value.get('id'), str) and isinstance(value.get('kinds'), list)
                    and all(isinstance(kind, str) and re.fullmatch(r'[a-z_]{1,60}', kind) for kind in value['kinds'])):
                paths = value.get('paths') if isinstance(value.get('paths'), list) else []
                moves = [item for item in value.get('moves', []) if isinstance(item, dict)][:20] if isinstance(value.get('moves'), list) else []
                return {'id': value['id'][:16], 'at': value.get('at'), 'kinds': value['kinds'][:32], 'held': value.get('held') is not False,
                        'paths': [item for item in paths if isinstance(item, str)][:20], 'moves': moves}
    except (OSError, UnicodeError):
        return None
    return None
