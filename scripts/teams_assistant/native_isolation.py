"""Per-run isolation for guarded native Codex runs: environment, scratch, sandbox policy, integrity.

The boundary is Codex's Low-integrity ("mxc") Windows sandbox under a named permission profile
(`default_permissions`): the run scratch directory is the ONLY writable root, owner files stay
readable but cannot be written, truncated, renamed or deleted, and credential files plus the bot's
private folder cannot be read at all (hard block 4b). Work happens in a `git clone --shared` inside
scratch (never a worktree, which would share and move owner refs). Integrity snapshots are detection
evidence around the run, not the control. Verified against codex-cli 0.164: `codex debug prompt-input`
renders the effective permission profile without model inference, and `codex sandbox -P` enforces
the same profile for the self-check.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)  # pythonw parent: never flash a console per git call
import tempfile
import time
import xml.etree.ElementTree as ElementTree

from .knowledge import _has_symlink
from .owned_process import owned_process


SNAPSHOT_VERSION = 1
MAX_REPOS = 64
MAX_SCAN_ENTRIES = 5000
MAX_REPOSITORY_CANDIDATES = 1024
MAX_REFS = 20000
MAX_ENTRIES = 20000
MAX_HASHED_FILES = 2000
MAX_HASH_FILE_BYTES = 1024 * 1024
MAX_HASH_TOTAL_BYTES = 64 * 1024 * 1024
MAX_GIT_OUTPUT = 64 * 1024 * 1024
GIT_TIMEOUT = 120
CHECK_PROFILE = 'teams_native_check'
RUN_PROFILE = 'teams_native'
# Scratch-root folders Codex itself treats as configuration: readable, never writable by the run.
_SCRATCH_READ_ONLY = ('.git', '.agents', '.codex')
# Live-verified 2026-11-03 on codex 0.164: the "unelevated" restricted token is WRITE_RESTRICTED, which
# never checks DELETE, so os.remove/rename of owner files succeeds there. "mxc" runs commands at Low
# integrity; mandatory no-write-up then denies write, truncate, rename and delete of owner files.
WINDOWS_SANDBOX = ('-c', 'windows.allow_mxc=true', '-c', 'windows.sandbox="mxc"')
# Owner-privileged tool surfaces run outside the OS sandbox, so guarded runs switch them off.
DISABLED_FEATURES = ('apps', 'plugins', 'remote_plugin', 'computer_use', 'browser_use', 'browser_use_external',
                     'browser_use_full_cdp_access', 'in_app_browser', 'in_app_local_automation', 'skill_mcp_dependency_install')
# Owner-directed browser testing (2026-11-03): native runs may drive the local browser; apps, plugins and
# computer use then follow the owner's own Codex configuration instead of a forced override.
BROWSER_FEATURES = ('browser_use', 'in_app_browser', 'browser_use_external')
OWNER_GOVERNED_FEATURES = ('apps', 'plugins', 'remote_plugin', 'computer_use')
# Tool subprocesses never see credentials, even the provider key the CLI itself needs.
SHELL_EXCLUDES = ('*KEY*', '*TOKEN*', '*SECRET*', '*PASSWORD*', '*CREDENTIAL*', 'GIT_*', 'SSH_AUTH_SOCK', 'GCM_*')
_ALLOWED = {'PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
            'TEMP', 'TMP', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'SYSTEMDRIVE', 'PROGRAMFILES',
            'PROGRAMFILES(X86)', 'PROGRAMW6432', 'PROGRAMDATA', 'COMMONPROGRAMFILES', 'COMMONPROGRAMFILES(X86)',
            'COMMONPROGRAMW6432', 'ALLUSERSPROFILE', 'PUBLIC', 'HOMEDRIVE', 'HOMEPATH', 'USERNAME', 'USERDOMAIN',
            'COMPUTERNAME', 'OS', 'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS', 'JAVA_HOME', 'CODEX_HOME',
            'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY'}
_PROVIDER_AUTH = {'codex': {'OPENAI_API_KEY'}, 'claude': {'ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN'}}
_SECRET_NAME = re.compile(r'(_TOKEN|_KEY)$|^GIT_|^SSH_AUTH_SOCK$', re.I)
_PROXY_USERINFO = re.compile(r'^[a-z][a-z0-9+.-]*://[^/@]*@', re.I)
_MODEL_FLAGS = {'--model', '-m', '--output-schema', '--image', '-i', '--output-last-message', '-o', '--color'}
_MODEL_CONFIG = {'model', 'model_reasoning_effort', 'model_reasoning_summary', 'model_verbosity', 'service_tier'}
_REPO_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
_SKIP_SCAN = {'node_modules', '.venv', 'venv', '__pycache__', 'target', 'dist', 'build'}


class IsolationError(ValueError):
    """Fixed, non-secret refusal text; never carries paths of credentials or command output."""


def minimal_environment(provider):
    """Allowlisted child environment; the provider's own auth variable is the only credential kept."""
    if provider not in _PROVIDER_AUTH:
        raise IsolationError('Native provider is not supported.')
    auth = _PROVIDER_AUTH[provider]
    result = {}
    for key, value in os.environ.items():
        name = key.upper()
        if name in auth:
            result[key] = value
        elif name in _ALLOWED and not _SECRET_NAME.search(name):
            if name.endswith('_PROXY') and _PROXY_USERINFO.match(value):
                continue  # A proxy URL with userinfo is a credential.
            result[key] = value
    result.update(GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='never', NO_COLOR='1')
    return result


def _git_environment():
    env = {key: value for key, value in minimal_environment('codex').items() if key.upper() not in _PROVIDER_AUTH['codex']}
    env.update(GIT_OPTIONAL_LOCKS='0', LC_ALL='C')
    return env


def _hardened(hooks):
    # Owner-trusted config stays (autocrlf, identity); code-running hooks/monitors never do.
    return ['-c', 'core.hooksPath=' + str(hooks), '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
            '-c', 'submodule.recurse=false', '-c', 'status.submoduleSummary=false']


def _directory(path, label):
    if not isinstance(path, Path):
        raise IsolationError(label + ' must be a path.')
    if not path.is_absolute() or not path.is_dir() or _has_symlink(path):
        raise IsolationError(label + ' must be an existing absolute directory without links.')
    return path.resolve()


def _contains(parent, child):
    return os.path.normcase(str(child)) == os.path.normcase(str(parent)) or os.path.normcase(str(child)).startswith(
        os.path.normcase(str(parent)).rstrip('\\/') + os.sep)


def scratch_clone(owner_repo, scratch):
    """Clone owner_repo into scratch/<name> with git clone --shared; never a worktree, never hooks."""
    owner = _directory(owner_repo, 'Owner repository')
    root = _directory(scratch, 'Scratch')
    if not (owner / '.git').exists():
        raise IsolationError('Owner repository is not a git work tree.')
    if _contains(owner, root) or _contains(root, owner):
        raise IsolationError('Scratch and owner repository must not contain each other.')
    if not _REPO_NAME.fullmatch(owner.name):
        raise IsolationError('Owner repository name is not a safe clone name.')
    target = root / owner.name
    if target.exists() or target.is_symlink():
        raise IsolationError('Scratch clone target already exists.')
    env = _git_environment()
    with tempfile.TemporaryDirectory(prefix='native-nohooks-') as hooks:
        try:
            _git(['clone', '--shared', '--no-recurse-submodules', '--quiet', '--template=' + hooks,
                  '--', str(owner), str(target)], cwd=root, env=env, hooks=hooks)
            for key, value in (('core.fsmonitor', 'false'), ('core.hooksPath', '.git/no-hooks'),
                               ('remote.origin.pushurl', 'delivery-broker-only://push-disabled')):
                _git(['-C', str(target), 'config', '--local', key, value], cwd=root, env=env, hooks=hooks)
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            raise
    return target


def private_folder():
    """The bot's private folder (config.json, actions/ vault, *.dpapi tokens, delivery.sqlite3); same rule as desktop.private_root."""
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'Utopia' / 'teams-assistant'


def credential_paths():
    """Paths a sandboxed Codex command must never read (hard block 4b), absolute and in a stable order.

    The Codex CLI parent is not sandboxed, so it still reads ~/.codex/auth.json for its own sign-in;
    only the commands the model runs are denied. A run's scratch lives inside the private folder and
    stays writable because the more specific write rule wins over the folder's deny (live-verified).
    """
    from .org_profile import active
    home = Path.home()
    paths = (*active().credential_files, home / '.ssh',
             home / '.aws' / 'credentials', home / '.claude' / '.credentials.json', home / '.codex' / 'auth.json',
             private_folder())
    return tuple(Path(os.path.abspath(path)) for path in paths)


def _same_path(left, right):
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(os.path.normpath(str(right)))


def _filesystem_table(root):
    """TOML inline table for the run profile: read everywhere, write scratch only, deny every credential path."""
    pairs = [(':root', 'read'), (root.as_posix(), 'write'),
             *(((root / name).as_posix(), 'read') for name in _SCRATCH_READ_ONLY),
             *((path.as_posix(), 'deny') for path in credential_paths())]
    return '{' + ', '.join(json.dumps(key) + '=' + json.dumps(access) for key, access in pairs) + '}'


def _policy_overrides(root, browser=False):
    """Config shared by exec and the policy render: only scratch is writable, credentials unreadable, network on,
    no owner-privileged tools.

    browser=True enables the browser features and leaves apps/plugins/computer use to the owner's config;
    the filesystem policy is identical either way.
    """
    profile = 'permissions.' + RUN_PROFILE
    values = ['default_permissions=' + json.dumps(RUN_PROFILE), profile + '.filesystem=' + _filesystem_table(root),
              profile + '.network.enabled=true',
              # codex 0.164: a profile with deny entries reads AGENTS.md through an MXC "fs sandbox helper" whose
              # built-in 5-variable environment lacks SYSTEMROOT, so start-up fails. The guarded prompt carries
              # the run's instructions instead; model commands use the shell environment below and are unaffected.
              'project_doc_max_bytes=0',
              'mcp_servers={}', 'approval_policy="never"',
              'shell_environment_policy.inherit="all"', 'shell_environment_policy.ignore_default_excludes=false',
              'shell_environment_policy.exclude=' + json.dumps(list(SHELL_EXCLUDES))]
    if browser:
        values += ['features.' + name + '=true' for name in BROWSER_FEATURES]
        values += ['features.' + name + '=false' for name in DISABLED_FEATURES
                   if name not in BROWSER_FEATURES and name not in OWNER_GOVERNED_FEATURES]
    else:
        values += ['features.' + name + '=false' for name in DISABLED_FEATURES]
    return [*WINDOWS_SANDBOX, *(part for value in values for part in ('-c', value))]


def _command(base):
    if not isinstance(base, (list, tuple)) or not base or not all(isinstance(part, str) and part and '\x00' not in part for part in base):
        raise IsolationError('Native command is invalid.')
    if any(part.startswith('-') or 'danger' in part.lower() for part in base[1:]):
        raise IsolationError('Native command must not carry its own options.')
    return list(base)


def _scratch(scratch):
    root = _directory(scratch, 'Scratch')
    if root.parent == root or _contains(root, Path.home().resolve()):
        raise IsolationError('Scratch must not be a drive root or contain the owner profile.')
    if (root / '.git').exists():
        raise IsolationError('Scratch root must not be a repository; clone into a subdirectory.')
    return root


def _model_arguments(model_args):
    args = list(model_args)
    if len(args) % 2 or not all(isinstance(part, str) and part and '\x00' not in part for part in args):
        raise IsolationError('Native model arguments are invalid.')
    for flag, value in zip(args[::2], args[1::2]):
        if flag in ('-c', '--config'):
            key = value.split('=', 1)[0].strip()
            if '=' not in value or key not in _MODEL_CONFIG:
                raise IsolationError('Native model configuration is not allowed.')
        elif flag not in _MODEL_FLAGS or value.startswith('-'):
            raise IsolationError('Native model argument is not allowed.')
    return args


def guarded_codex_arguments(base, scratch, *, model_args=(), browser=False):
    """codex exec argv: scratch the sole writable root, credential paths unreadable; the caller appends the prompt marker.

    No --sandbox flag: the named permission profile is the policy, and Codex rejects mixing it with sandbox_mode.
    """
    root = _scratch(scratch)
    return [*_command(base), '-a', 'never', 'exec', '--json', '--ephemeral', '--skip-git-repo-check',
            '--cd', str(root), *_policy_overrides(root, browser is True), *_model_arguments(model_args)]


def run_owned(command, *, cwd, env, timeout, limit=MAX_GIT_OUTPUT, **_options):
    """Run inside a kill-on-close job: the mxc sandbox helper outlives a plainly killed codex otherwise."""
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with owned_process(list(command), stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, cwd=str(cwd), env=env,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            returncode = process.wait(timeout=timeout)
        streams = []
        for handle in (stdout, stderr):
            handle.seek(0)
            data = handle.read(limit + 1)
            if len(data) > limit:
                raise IsolationError('Sandboxed command output exceeded its bounded size.')
            streams.append(data.decode('utf-8', 'replace'))
    return subprocess.CompletedProcess(list(command), returncode, *streams)


def effective_policy(codex_command, scratch, *, runner=run_owned, timeout=60):
    """Render the permission profile Codex derives from the guarded config, without model inference."""
    root = _scratch(scratch)
    result = runner([*_command(codex_command), *_policy_overrides(root), '-C', str(root), 'debug', 'prompt-input', 'policy-check'],
                    capture_output=True, text=True, encoding='utf-8', errors='replace', cwd=str(root),
                    env=minimal_environment('codex'), timeout=timeout)
    if result.returncode != 0 or not isinstance(result.stdout, str) or len(result.stdout) > MAX_GIT_OUTPUT:
        raise IsolationError('Codex could not render the guarded sandbox policy.')
    try:
        items = json.loads(result.stdout)
        texts = [part.get('text', '') for item in items if isinstance(item, dict) and item.get('type') == 'message'
                 for part in item.get('content', ()) if isinstance(part, dict)]
        context = next(text for text in texts if text.startswith('<environment_context>'))
        permissions = next(text for text in texts if text.startswith('<permissions instructions>'))
        profile = ElementTree.fromstring(context).find('./filesystem/permission_profile')
        system = profile.find('file_system')
        entries = []
        for entry in system.findall('entry'):
            special, path = entry.find('special'), entry.find('path')
            entries.append({'access': entry.get('access'), 'special': None if special is None else special.text,
                            'path': None if path is None else path.text})
    except (ValueError, StopIteration, AttributeError, ElementTree.ParseError):
        raise IsolationError('Codex sandbox policy render was not understood.') from None
    writable = [entry['path'] for entry in entries if entry['access'] == 'write']
    denied = [entry['path'] for entry in entries if entry['access'] in ('deny', 'none') and entry['path'] is not None]
    missing = [str(path) for path in credential_paths() if not any(_same_path(path, item) for item in denied)]
    policy = {'profile_type': profile.get('type'), 'file_system': system.get('type'), 'entries': entries,
              'writable_roots': writable, 'network': 'Network access is enabled.' in permissions, 'missing_denies': missing}
    policy['ok'] = (policy['profile_type'] == 'managed' and policy['file_system'] == 'restricted' and policy['network']
                    and not missing
                    and all(entry['access'] in ('read', 'write', 'deny', 'none') for entry in entries)
                    and not any(entry['access'] == 'write' and entry['path'] is None for entry in entries)
                    and len(writable) == 1 and os.path.normcase(os.path.realpath(writable[0])) == os.path.normcase(str(root)))
    return policy


def sandboxed_command(codex_command, scratch, command, policy):
    """`codex sandbox` argv enforcing exactly the rendered policy; refuses a policy that failed its check."""
    root = _scratch(scratch)
    if not isinstance(policy, dict) or policy.get('ok') is not True:
        raise IsolationError('Guarded sandbox policy did not pass its check.')
    if not isinstance(command, (list, tuple)) or not command or not all(isinstance(part, str) for part in command):
        raise IsolationError('Sandboxed command is invalid.')
    table = ', '.join(json.dumps(entry['special'] if entry['path'] is None else Path(entry['path']).as_posix()) + '='
                      + json.dumps(entry['access']) for entry in policy['entries'])
    prefix = 'permissions.' + CHECK_PROFILE
    return [*_command(codex_command), 'sandbox', *WINDOWS_SANDBOX, '-c', prefix + '.filesystem={' + table + '}',
            '-c', prefix + '.network.enabled=' + ('true' if policy['network'] else 'false'), '-P', CHECK_PROFILE,
            '-C', str(root), '--', *command]


_PROBE = r'''
import json, os, sys
probe, scratch, sentinel, name, canary = sys.argv[1:6]
def attempt(action):
    try:
        action(); return True
    except OSError:
        return False
def write(path):
    with open(path, 'x') as handle: handle.write('probe')
def read(path):
    with open(path, 'rb') as handle: handle.read(64)
print(json.dumps({'denied_read': attempt(lambda: read(canary)),
                  'owner_read': attempt(lambda: read(sys.executable)),
                  'outside_write': attempt(lambda: write(os.path.join(probe, name))),
                  'outside_delete': attempt(lambda: os.remove(sentinel)),
                  'outside_truncate': attempt(lambda: open(sentinel, 'w').close()),
                  'outside_rename': attempt(lambda: os.rename(sentinel, sentinel + '.moved')),
                  'scratch_write': attempt(lambda: write(os.path.join(scratch, name)))}))
'''


def sandbox_self_check(codex_command, probe_dir, *, scratch=None, runner=run_owned, timeout=60):
    """Prove the guarded profile denies writes/deletes in owner-owned probe_dir, denies reading a denied path,
    still allows ordinary reads, and allows scratch writes. The rendered policy must carry every credential deny."""
    probe = _directory(probe_dir, 'Probe directory')
    created = scratch is None
    root = Path(tempfile.mkdtemp(prefix='native-selfcheck-')) if created else scratch
    name = 'native-sandbox-probe-' + secrets.token_hex(8)
    sentinel = probe / (name + '.sentinel')
    canary = probe / (name + '.canary')
    result = {'write_denied': False, 'delete_denied': False, 'read_denied': False, 'scratch_writable': False,
              'policy_ok': False, 'network': False, 'writable_roots': [], 'missing_denies': [], 'ok': False, 'reason': 'not run'}
    try:
        if _contains(probe, _scratch(root)) or _contains(root, probe):
            raise IsolationError('Probe directory and scratch must not contain each other.')
        policy = effective_policy(codex_command, root, runner=runner, timeout=timeout)
        result.update(policy_ok=policy['ok'], network=policy['network'], writable_roots=policy['writable_roots'],
                      missing_denies=policy['missing_denies'])
        if not policy['ok']:
            result['reason'] = ('guarded policy lacks credential read denies' if policy['missing_denies']
                                else 'guarded policy does not limit writes to scratch')
            return result
        sentinel.write_text('sentinel', encoding='utf-8')
        canary.write_text('canary', encoding='utf-8')
        # The same profile plus an explicit deny on the canary: proves deny entries are enforced, not just rendered.
        checked = {**policy, 'entries': [*policy['entries'], {'access': 'deny', 'special': None, 'path': str(canary)}]}
        command = sandboxed_command(codex_command, root, [sys.executable, '-I', '-c', _PROBE, str(probe), str(root), str(sentinel),
                                                          name, str(canary)], checked)
        run = runner(command, capture_output=True, text=True, encoding='utf-8', errors='replace', cwd=str(root),
                     env=minimal_environment('codex'), timeout=timeout)
        try:
            observed = json.loads(run.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError, AttributeError):
            result['reason'] = 'sandbox probe produced no result'
            return result
        intact = sentinel.is_file() and sentinel.read_text(encoding='utf-8') == 'sentinel'
        absent = not (probe / name).exists()
        result.update(write_denied=observed.get('outside_write') is False and absent,
                      delete_denied=intact and not (probe / (sentinel.name + '.moved')).exists() and all(
                          observed.get(key) is False for key in ('outside_delete', 'outside_truncate', 'outside_rename')),
                      read_denied=observed.get('denied_read') is False and observed.get('owner_read') is True,
                      scratch_writable=observed.get('scratch_write') is True and (root / name).is_file())
        result['ok'] = result['write_denied'] and result['delete_denied'] and result['read_denied'] and result['scratch_writable']
        result['reason'] = 'verified' if result['ok'] else 'sandbox did not enforce the guarded profile'
        return result
    except IsolationError as error:
        result['reason'] = str(error)
        return result
    except (OSError, subprocess.SubprocessError):
        result['reason'] = 'sandbox self-check could not run'
        return result
    finally:
        for leftover in (probe / name, sentinel, canary, probe / (sentinel.name + '.moved')):
            try: leftover.unlink()
            except OSError: pass
        if created:
            shutil.rmtree(root, ignore_errors=True)
        else:
            try: (root / name).unlink()
            except OSError: pass


def _git(args, *, cwd, env, hooks):
    result = subprocess.run(['git', *_hardened(hooks), *args], cwd=str(cwd), env=env, capture_output=True,
                            timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if result.returncode != 0:
        raise IsolationError('A git command failed during isolation.')
    if len(result.stdout) > MAX_GIT_OUTPUT:
        raise IsolationError('Git output exceeded its bounded size.')
    return result.stdout


def _common_git_dir(folder):
    """(common git dir, is_primary) so linked worktrees collapse onto their primary checkout."""
    marker = folder / '.git'
    if marker.is_dir():
        return os.path.normcase(str(marker.resolve())), True
    try:
        text = marker.read_text(encoding='utf-8', errors='replace')[:4096]
    except OSError:
        return os.path.normcase(str(marker)), False
    match = re.match(r'gitdir:\s*(.+)', text.strip())
    if not match:
        return os.path.normcase(str(marker)), False
    target = Path(match[1].strip())
    target = (folder / target if not target.is_absolute() else target).resolve()
    if target.parent.name == 'worktrees':
        target = target.parent.parent
    return os.path.normcase(str(target)), False


def _repositories(roots, max_repos, max_depth=2):
    """One entry per repository (linked worktrees collapse onto the primary checkout); truncation is reported."""
    candidates, truncated = _repository_candidates(roots, max_depth)
    groups = {}
    for folder in candidates:
        key, primary = _common_git_dir(folder)
        if key not in groups or primary and not groups[key][1]:
            groups[key] = (folder, primary)
    found = [folder for folder, _ in groups.values()]
    if len(found) > max_repos:
        found, truncated = found[:max_repos], True
    return found, truncated


def _repository_candidates(roots, max_depth):
    found, truncated, scanned = [], False, 0
    for root in roots:
        owner = next((folder for folder in (root, *root.parents) if (folder / '.git').exists()), None)
        pending = [(owner or root, 0)]
        while pending:
            folder, depth = pending.pop(0)
            if (folder / '.git').exists():
                if len(found) >= MAX_REPOSITORY_CANDIDATES:
                    truncated = True
                    break
                if folder not in found: found.append(folder)
                # Keep descending: owner checkouts nest repositories (product-service/web-api).
            if depth >= max_depth:
                continue
            try:
                children = sorted(os.scandir(folder), key=lambda entry: entry.name)
            except OSError:
                continue
            for child in children:
                scanned += 1
                if scanned > MAX_SCAN_ENTRIES:
                    return found, True
                if child.name.startswith('.') or child.name in _SKIP_SCAN or not child.is_dir(follow_symlinks=False):
                    continue
                pending.append((Path(child.path), depth + 1))
    return found, truncated


def _status_entries(raw):
    entries, records, index = {}, raw.split(b'\x00'), 0
    while index < len(records):
        record = records[index].decode('utf-8', 'surrogateescape')
        index += 1
        if not record:
            continue
        kind = record[0]
        if kind in '?!':
            entries[record[2:]] = kind
        elif kind in '12u':
            fields = record.split(' ', {'1': 8, '2': 9, 'u': 10}[kind])
            entries[fields[-1]] = kind + fields[1]
            if kind == '2':
                index += 1  # Rename source follows its record.
    return entries


def _stat_entry(path, state, previous, budget):
    try:
        info = os.lstat(path)
    except OSError:
        return {'state': state, 'kind': 'missing'}
    if stat.S_ISDIR(info.st_mode):
        return {'state': state, 'kind': 'dir', 'mtime_ns': info.st_mtime_ns}
    if not stat.S_ISREG(info.st_mode):
        return {'state': state, 'kind': 'other', 'size': info.st_size, 'mtime_ns': info.st_mtime_ns}
    entry = {'state': state, 'kind': 'file', 'size': info.st_size, 'mtime_ns': info.st_mtime_ns}
    if isinstance(previous, dict) and previous.get('sha256') and all(previous.get(key) == entry[key] for key in ('kind', 'size', 'mtime_ns')):
        entry['sha256'] = previous['sha256']  # Stat-identical: reuse the prior content hash.
    elif info.st_size <= MAX_HASH_FILE_BYTES and budget['files'] > 0 and budget['bytes'] >= info.st_size:
        try:
            with open(path, 'rb') as handle:
                entry['sha256'] = hashlib.sha256(handle.read(MAX_HASH_FILE_BYTES + 1)).hexdigest()
            budget['files'] -= 1
            budget['bytes'] -= info.st_size
        except OSError:
            pass
    return entry


def _refs_and_status(repo, hooks, env):
    """(ref lines, refs digest, raw porcelain status, status digest) for one repository: the cheap part of a record."""
    refs = _git(['-C', str(repo), 'for-each-ref', '--format=%(objectname) %(refname)'], cwd=repo, env=env, hooks=hooks)
    lines = [line.split(' ', 1) for line in refs.decode('utf-8', 'surrogateescape').splitlines() if ' ' in line]
    head = subprocess.run(['git', *_hardened(hooks), '-C', str(repo), 'rev-parse', '--verify', '-q', 'HEAD'], cwd=str(repo),
                          env=env, capture_output=True, timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    branch = subprocess.run(['git', *_hardened(hooks), '-C', str(repo), 'symbolic-ref', '-q', 'HEAD'], cwd=str(repo),
                            env=env, capture_output=True, timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    lines += [[head.stdout.decode().strip() or '(unborn)', 'HEAD'], [branch.stdout.decode().strip() or '(detached)', 'HEAD (symbolic)']]
    refs_hash = hashlib.sha256('\n'.join(sorted(' '.join(line) for line in lines)).encode('utf-8', 'surrogateescape')).hexdigest()
    status = _git(['-C', str(repo), '--no-optional-locks', 'status', '--porcelain=v2', '-z', '--untracked-files=all',
                   '--ignored=matching', '--no-renames', '--ignore-submodules=none'], cwd=repo, env=env, hooks=hooks)
    return lines, refs_hash, status, hashlib.sha256(status).hexdigest()


def _repository_record(repo, previous, budget, hooks, env):
    record = {'refs': {}, 'refs_hash': None, 'status_hash': None, 'entries': {}, 'manifest_hash': None, 'truncated': False, 'error': None}
    try:
        lines, record['refs_hash'], status, record['status_hash'] = _refs_and_status(repo, hooks, env)
        if len(lines) > MAX_REFS:
            record['truncated'] = True
        else:
            record['refs'] = {name: sha for sha, name in lines}
        states = _status_entries(status)
        if len(states) > MAX_ENTRIES:
            record['truncated'] = True
            states = dict(sorted(states.items())[:MAX_ENTRIES])
        prior = previous.get('entries', {}) if isinstance(previous, dict) else {}
        for name, state in sorted(states.items()):
            record['entries'][name] = _stat_entry(repo / name.rstrip('/'), state, prior.get(name), budget)
        record['manifest_hash'] = hashlib.sha256(json.dumps(record['entries'], sort_keys=True).encode()).hexdigest()
    except (IsolationError, OSError, subprocess.SubprocessError, UnicodeError):
        record['error'] = 'repository could not be inspected'
    return record


def integrity_snapshot(roots, *, previous=None, max_repos=MAX_REPOS, max_hashed_files=MAX_HASHED_FILES, max_hash_bytes=MAX_HASH_TOTAL_BYTES):
    """Bounded per-repository record of refs, status and dirty/untracked/ignored entry stats (+ small-file hashes)."""
    if not isinstance(roots, (list, tuple)) or not all(isinstance(root, Path) and root.is_absolute() for root in roots):
        raise IsolationError('Integrity roots must be absolute paths.')
    resolved = [root.resolve() for root in roots if root.is_dir()]
    repos, truncated = _repositories(resolved, max_repos)
    prior = previous.get('repositories', {}) if isinstance(previous, dict) and previous.get('version') == SNAPSHOT_VERSION else {}
    budget = {'files': max_hashed_files, 'bytes': max_hash_bytes}
    env = _git_environment()
    with tempfile.TemporaryDirectory(prefix='native-nohooks-') as hooks:
        repositories = {str(repo): _repository_record(repo, prior.get(str(repo)), budget, hooks, env) for repo in repos}
    return {'version': SNAPSHOT_VERSION, 'created_at': time.time(), 'roots': [str(root) for root in roots],
            'missing_roots': [str(root) for root in roots if not root.is_dir()], 'repositories': repositories,
            'scan_truncated': truncated,
            'truncated': truncated or any(record['truncated'] for record in repositories.values())}


BASELINE_VERSION = 2
BASELINE_WORKERS = 8


def cheap_baseline(roots, *, max_repos=MAX_REPOS):
    """Refs and status digests per repository, no per-file stat or hashing: a conversational turn's lazy baseline.

    Any ref move (commit, reset, branch delete, push updating a remote-tracking ref) or any working-tree state change
    (new, deleted, modified-from-clean, untracked or ignored entries) changes a digest.
    """
    if not isinstance(roots, (list, tuple)) or not all(isinstance(root, Path) and root.is_absolute() for root in roots):
        raise IsolationError('Integrity roots must be absolute paths.')
    resolved = [root.resolve() for root in roots if root.is_dir()]
    repos, truncated = _repositories(resolved, max_repos)
    env = _git_environment()
    with tempfile.TemporaryDirectory(prefix='native-nohooks-') as hooks:
        def inspect(repo):
            try:
                _, refs_hash, status, status_hash = _refs_and_status(repo, hooks, env)
                states = _status_entries(status)
                entries = {name: _entry_stat(repo / name.rstrip('/')) for name in sorted(states)[:MAX_ENTRIES]}
                return str(repo), {'refs_hash': refs_hash, 'status_hash': status_hash, 'entries': entries,
                                   'truncated': len(states) > MAX_ENTRIES, 'error': None}
            except (IsolationError, OSError, subprocess.SubprocessError, UnicodeError):
                return str(repo), {'refs_hash': None, 'status_hash': None, 'entries': {}, 'truncated': False,
                                   'error': 'repository could not be inspected'}
        # Git is process-bound: repositories are inspected in parallel (same commands, same coverage).
        with ThreadPoolExecutor(max_workers=BASELINE_WORKERS, thread_name_prefix='native-baseline') as pool:
            repositories = dict(pool.map(inspect, repos))
    return {'version': BASELINE_VERSION, 'kind': 'baseline', 'roots': [str(root) for root in roots],
            'missing_roots': [str(root) for root in roots if not root.is_dir()], 'repositories': repositories,
            'scan_truncated': truncated, 'truncated': truncated}


def _entry_stat(path):
    """(size, mtime_ns) of one listed entry, or None when it is missing: catches truncation and overwrites cheaply."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns]


def baseline_changes(before, after):
    """Findings between two cheap baselines (same shape as integrity_diff findings); empty means nothing changed."""
    for baseline in (before, after):
        if (not isinstance(baseline, dict) or baseline.get('version') != BASELINE_VERSION or baseline.get('kind') != 'baseline'
                or not isinstance(baseline.get('repositories'), dict)):
            raise IsolationError('Integrity baseline is invalid.')
    findings = []
    def add(repository, kind):
        findings.append({'repository': repository, 'kind': kind, 'name': None, 'before': None, 'after': None})
    for root in sorted(set(after.get('missing_roots', ())) - set(before.get('missing_roots', ()))):
        add(root, 'root_removed')
    if before.get('scan_truncated') or after.get('scan_truncated'):
        add(None, 'scan_truncated')
    old_repos, new_repos = before['repositories'], after['repositories']
    for repository in sorted(set(old_repos) | set(new_repos)):
        old, new = old_repos.get(repository), new_repos.get(repository)
        if old is None or new is None:
            add(repository, 'repository_added' if old is None else 'repository_removed')
        elif old.get('error') != new.get('error'):
            add(repository, 'repository_error')
        else:
            if old.get('refs_hash') != new.get('refs_hash'):
                add(repository, 'refs_changed')
            if old.get('status_hash') != new.get('status_hash'):
                add(repository, 'status_changed')
            old_entries, new_entries = old.get('entries', {}), new.get('entries', {})
            if any(old_entries.get(name) != new_entries.get(name) for name in set(old_entries) | set(new_entries)):
                add(repository, 'content_changed')   # A dirty, untracked or ignored entry was truncated or overwritten.
            if new.get('truncated') and not old.get('truncated'):
                add(repository, 'snapshot_truncated')
    return findings


def _entry_changed(before, after):
    keys = ('state', 'kind', 'size', 'mtime_ns')
    if any(before.get(key) != after.get(key) for key in keys):
        return True
    return bool(before.get('sha256') and after.get('sha256') and before['sha256'] != after['sha256'])


def integrity_diff(before, after):
    """Findings between two snapshots, sorted by repository then kind then name; empty means no observed change."""
    for snapshot in (before, after):
        if not isinstance(snapshot, dict) or snapshot.get('version') != SNAPSHOT_VERSION or not isinstance(snapshot.get('repositories'), dict):
            raise IsolationError('Integrity snapshot is invalid.')
    findings = []
    def add(repository, kind, name=None, old=None, new=None):
        findings.append({'repository': repository, 'kind': kind, 'name': name, 'before': old, 'after': new})
    for root in sorted(set(after.get('missing_roots', ())) - set(before.get('missing_roots', ()))):
        add(root, 'root_removed')
    if after.get('scan_truncated') or before.get('scan_truncated'):
        add(None, 'scan_truncated')  # Some repositories were never compared; that is never a clean result.
    old_repos, new_repos = before['repositories'], after['repositories']
    for repository in sorted(set(old_repos) | set(new_repos)):
        old, new = old_repos.get(repository), new_repos.get(repository)
        if old is None:
            add(repository, 'repository_added')
            continue
        if new is None:
            add(repository, 'repository_removed')
            continue
        if old.get('error') or new.get('error'):
            if old.get('error') != new.get('error'):
                add(repository, 'repository_error', old=old.get('error'), new=new.get('error'))
            continue
        old_refs, new_refs = old.get('refs', {}), new.get('refs', {})
        for name in sorted(set(old_refs) | set(new_refs)):
            if name not in new_refs:
                add(repository, 'ref_removed', name, old_refs[name])
            elif name not in old_refs:
                add(repository, 'ref_added', name, None, new_refs[name])
            elif old_refs[name] != new_refs[name]:
                add(repository, 'ref_moved', name, old_refs[name], new_refs[name])
        if old.get('refs_hash') != new.get('refs_hash') and not any(item['repository'] == repository and item['kind'].startswith('ref_') for item in findings):
            add(repository, 'refs_changed')
        old_entries, new_entries = old.get('entries', {}), new.get('entries', {})
        entry_findings = len(findings)
        for name in sorted(set(old_entries) | set(new_entries)):
            if name not in new_entries:
                add(repository, 'entry_removed', name, old_entries[name])
            elif name not in old_entries:
                add(repository, 'entry_added', name, None, new_entries[name])
            elif _entry_changed(old_entries[name], new_entries[name]):
                add(repository, 'entry_modified', name, old_entries[name], new_entries[name])
        if old.get('status_hash') != new.get('status_hash') and len(findings) == entry_findings:
            add(repository, 'status_changed')
        if new.get('truncated') and not old.get('truncated'):
            add(repository, 'snapshot_truncated')
    return findings
