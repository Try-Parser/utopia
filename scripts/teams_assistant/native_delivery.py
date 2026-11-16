"""Trusted delivery broker for native runs: push, PR, merge and Jira comment as the owner.

The agent never holds write credentials. It asks for a structured delivery and
this broker re-validates it with native_guard, then performs it with hardened
git or bounded REST calls. Git runs only in a broker-owned quarantine bare
repository; the agent clone is read solely through ``git fetch`` (upload-pack),
never status/diff/checkout, so its hooks, fsmonitor, filters and url rewrites
cannot run or redirect anything. The push URL comes from the owner's repository
configuration, never from the agent clone. Tokens reach git only through the
GIT_ASKPASS helper's environment and REST only through an Authorization header.
Every policy refusal raises native_guard.GuardRefusal; transport failures raise
DeliveryError. Both carry fixed, non-secret text.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import org_profile
from .knowledge import MAX_JSON, _NoRedirect, _bitbucket_origin, _has_symlink
from .native_guard import (GuardRefusal, commit_deletion_findings, is_protected_branch,
                           normalize_branch, parse_push_refspec, protected_patterns, validate_delivery)
from .privacy import contains_sensitive_material
from .resource_limits import GIT_OUTPUT_BYTES


BITBUCKET_API = 'https://api.bitbucket.org/2.0/repositories/'
GIT_USERNAME = 'x-bitbucket-api-token-auth'
MAX_BODY = 8000
MAX_ATTRIBUTION = 400
MAX_CREDENTIAL_FILE = 65536
GIT_TIMEOUT = 300
HTTP_TIMEOUT = 20
NULL_SHA = re.compile(r'0{40}(?:0{24})?\Z')
SHA = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
ENVIRONMENT_ALLOWLIST = ('PATH', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP')
# Per-command hardening on top of the broker global file: the quarantine's own
# config is broker-written, and these also cover upload-pack/hook children.
HARDENING = ('core.fsmonitor=false', 'transfer.fsckObjects=true', 'fetch.fsckObjects=true',
             'credential.helper=', 'protocol.allow=never', 'protocol.https.allow=always',
             'http.followRedirects=false', 'submodule.recurse=false', 'fetch.recurseSubmodules=false',
             'push.recurseSubmodules=no', 'gc.auto=0', 'maintenance.auto=false', 'core.symlinks=false',
             'push.followTags=false', 'push.gpgSign=false', 'advice.pushUpdateRejected=false')
ASKPASS = '''#!/bin/sh
# Native delivery broker credential helper: values come only from this process environment.
case "$1" in
  Username*|username*) printf '%s\\n' "$NATIVE_BROKER_GIT_USERNAME" ;;
  *) printf '%s\\n' "$NATIVE_BROKER_GIT_TOKEN" ;;
esac
'''
PRE_PUSH = '''import json, os, sys
sys.path.insert(0, {package_root!r})
from teams_assistant.native_guard import GuardRefusal, is_protected_branch, normalize_branch
try:
    patterns = tuple(json.loads(os.environ['NATIVE_BROKER_PROTECTED']))
    lines = [line.split() for line in sys.stdin.read().splitlines() if line.strip()]
    if not lines:
        sys.exit(1)
    for parts in lines:
        if len(parts) != 4 or set(parts[1]) == {{'0'}} or not parts[2].startswith('refs/heads/'):
            sys.exit(1)
        if is_protected_branch(normalize_branch(parts[2]), patterns):
            sys.exit(1)
except (KeyError, ValueError, TypeError, GuardRefusal):
    sys.exit(1)
sys.exit(0)
'''


INACCESSIBLE = 'inaccessible'  # protected_refs value: the owner credential has no access to the repository.
REFS_WORKERS = 16  # Bounded ls-remote pool: a 50+ repository watch list stays well under 20 s per sweep.


class DeliveryError(RuntimeError):
    """A delivery could not be completed; the fixed text is safe to show."""


def _opener():
    # No environment proxy and no redirects: the Authorization header goes only
    # to the fixed TLS origin it was built for.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open


def read_credential_values(path) -> dict:
    """Parent-only bounded KEY=VALUE store reader; never expose its result to a model."""
    try:
        path = Path(path).expanduser().absolute()
        if _has_symlink(path) or not path.is_file() or path.stat().st_size > MAX_CREDENTIAL_FILE:
            raise ValueError
        values = {}
        for line in path.read_bytes().decode('utf-8-sig').split('\n'):
            match = re.fullmatch(r'\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*', line.rstrip('\r'))
            if match:
                values[match[1]] = match[2].strip('\'"')
    except (OSError, UnicodeError, KeyError, ValueError):
        raise DeliveryError('Delivery credentials are unavailable.') from None
    return values


def _workspace():
    """The owner Bitbucket workspace (atlassian.bitbucket_workspace); delivery is unavailable without it."""
    workspace = org_profile.active().bitbucket_workspace
    if not workspace:
        raise DeliveryError('Bitbucket delivery needs a configured owner workspace.')
    return workspace


def _jira_site():
    site = org_profile.active().atlassian_site
    if not site:
        raise DeliveryError('Jira delivery needs a configured Atlassian site.')
    return site


def read_delivery_credentials(path=None) -> dict:
    """Owner delivery credentials from the configured CRLF KEY=VALUE file; values are never logged."""
    path = path or org_profile.active().delivery_credentials
    if path is None:
        raise DeliveryError('Delivery credentials are unavailable.')
    try:
        values = read_credential_values(path)
        keys = org_profile.active().credential_keys   # organization.owner.credential_keys
        result = {'email': values[keys['email']], 'jira_token': values[keys['jira_token']],
                  'bitbucket_token': values[keys['bitbucket_token']]}
    except KeyError:
        raise DeliveryError('Delivery credentials are unavailable.') from None
    if (any(not item or len(item) > 4096 or CONTROL.search(item) or '\r' in item or '\n' in item for item in result.values())
            or not re.fullmatch(r'[^@\s:]{1,200}@[A-Za-z0-9.-]{1,200}', result['email'])):
        raise DeliveryError('Delivery credentials are unavailable.')
    return result


def _text(value, name, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise GuardRefusal(f'The delivery {name} is missing or too long.')
    if CONTROL.search(value):
        raise GuardRefusal(f'The delivery {name} contains control characters.')
    if contains_sensitive_material(value):
        raise GuardRefusal(f'The delivery {name} looks like it contains a credential; nothing was sent.')
    return value


def _unprotected(branch, patterns, name='branch'):
    # Defense in depth after validate_delivery: the target is re-checked here.
    if is_protected_branch(branch, patterns):
        raise GuardRefusal(f'The delivery {name} is protected; the broker never pushes or merges into it.')
    return branch


def _repository(value):
    """Guard-normalized `slug` or `<workspace>/slug` to the slug in the owner workspace."""
    workspace, _, slug = value.rpartition('/')
    if workspace not in ('', org_profile.active().bitbucket_workspace or '/'):
        raise GuardRefusal('The delivery repository is outside the owner Bitbucket workspace.')
    return slug


class DeliveryBroker:
    """Executes guard-validated deliveries with the owner identity; returns receipts without secrets."""

    def __init__(self, private_dir: Path, preferences: dict, *, credentials=read_delivery_credentials,
                 runner=subprocess.run, http=urllib.request.urlopen, clock=time.time, remote_resolver=None):
        self.private_dir = Path(private_dir)
        if not self.private_dir.is_absolute() or _has_symlink(self.private_dir):
            raise DeliveryError('Delivery state must use a safe local directory.')
        self.preferences = dict(preferences or {})
        self.patterns = protected_patterns(self.preferences)
        self.credentials, self.runner, self.clock = credentials, runner, clock
        # The plain stdlib urlopen follows redirects with the Authorization header;
        # it is replaced by the redirect-refusing, proxy-free opener.
        self.http = _opener() if http is urllib.request.urlopen else http
        self.remote_resolver = remote_resolver or self._owner_remote
        self.root = self.private_dir / 'delivery'

    # ---- receipts -------------------------------------------------------------
    def _receipt(self, kind, target, attribution, **evidence):
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.clock()))
        identity = hashlib.sha256(json.dumps([kind, target, evidence, at], sort_keys=True).encode()).hexdigest()[:24]
        return {'kind': kind, 'id': kind.replace('_', '-') + '-' + identity, 'target': target, **evidence,
                'attribution': attribution, 'at': at}

    def _validate(self, request, kind):
        if not isinstance(request, dict) or request.get('kind') != kind:
            raise GuardRefusal('The delivery request kind does not match the broker action.')
        # The broker re-runs the shared guard (exact keys, protected targets, sizes,
        # projects) so a bypassed caller cannot widen the request.
        return validate_delivery(request, self.preferences)

    # ---- git ------------------------------------------------------------------
    def _prepare(self):
        try:
            hooks = self.root / 'hooks'
            for folder in (self.root, hooks, self.root / 'template', self.root / 'quarantine'):
                folder.mkdir(parents=True, exist_ok=True)
                if _has_symlink(folder) or not folder.is_dir():
                    raise OSError
            package_root = Path(__file__).resolve().parents[1]
            files = {self.root / 'askpass.sh': ASKPASS, hooks / 'pre-push-check.py': PRE_PUSH.format(package_root=str(package_root)),
                     hooks / 'pre-push': '#!/bin/sh\nexec ' + shlex.quote(Path(sys.executable).as_posix()) + ' -I '
                     + shlex.quote((hooks / 'pre-push-check.py').as_posix()) + ' "$@"\n',
                     self.root / 'gitconfig': ''.join((
                         '[core]\n\thooksPath = ' + hooks.as_posix() + '\n\tfsmonitor = false\n',
                         '[transfer]\n\tfsckObjects = true\n[credential]\n\thelper =\n',
                         '[protocol]\n\tallow = never\n[protocol "https"]\n\tallow = always\n',
                         '[http]\n\tfollowRedirects = false\n[gc]\n\tauto = 0\n',
                         '[init]\n\ttemplateDir = ' + (self.root / 'template').as_posix() + '\n'))}
            for path, content in files.items():
                if _has_symlink(path) or (path.exists() and not path.is_file()):
                    raise OSError
                path.write_text(content, encoding='utf-8', newline='\n')
                if path.suffix != '.py' and path.name != 'gitconfig':
                    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            raise DeliveryError('Delivery state is unavailable.') from None
        return hooks

    def _environment(self, credentials=None):
        environment = {key: os.environ[key] for key in ENVIRONMENT_ALLOWLIST if key in os.environ}
        environment.update({'HOME': str(self.root), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': str(self.root / 'gitconfig'),
                            'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never', 'GIT_NO_LAZY_FETCH': '1',
                            'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0', 'LC_ALL': 'C',
                            'NATIVE_BROKER_PROTECTED': json.dumps(list(self.patterns))})
        if credentials is not None:
            environment.update({'GIT_ASKPASS': (self.root / 'askpass.sh').as_posix(),
                                'NATIVE_BROKER_GIT_USERNAME': GIT_USERNAME,
                                'NATIVE_BROKER_GIT_TOKEN': credentials['bitbucket_token']})
        return environment

    def _git(self, *args, git_dir=None, url=None, local=False, credentials=None, failure='A git delivery step failed.'):
        hooks = self.root / 'hooks'
        command = ['git', '--no-pager', '-c', 'core.hooksPath=' + hooks.as_posix()]
        for setting in HARDENING:
            command += ['-c', setting]
        if local or (url or '').startswith('file:'):
            command += ['-c', 'protocol.file.allow=always']
        if git_dir is not None:
            command += ['--git-dir=' + str(git_dir)]
        command += list(args)
        try:
            result = self.runner(command, cwd=str(self.root), env=self._environment(credentials), stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=GIT_TIMEOUT, check=False,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.SubprocessError):
            raise DeliveryError(failure) from None
        if result.returncode or len(result.stdout or b'') > GIT_OUTPUT_BYTES:
            error = DeliveryError(failure)
            error.stderr = bytes(result.stderr or b'')[-4096:]  # local diagnostics only; never sent to Teams.
            raise error
        return bytes(result.stdout or b'').decode('utf-8', 'replace')

    def _owner_remote(self, repository):
        """HTTPS push URL from the owner's configured repository, never from an agent clone."""
        candidates = []
        for folder in self.preferences.get('work_folders', []):
            root = Path(folder)
            if root.is_absolute() and root.is_dir() and not _has_symlink(root):
                candidates.append(root)
                try:
                    candidates.extend(sorted(item for item in root.iterdir() if item.is_dir() and not _has_symlink(item))[:200])
                except OSError:
                    pass
        for root in candidates:
            # Per-run agent clones are `git clone --shared` (objects/info/alternates);
            # they are agent-writable, so their config is never a source of truth.
            if not (root / '.git').is_dir() or _has_symlink(root / '.git') or (root / '.git' / 'objects' / 'info' / 'alternates').exists():
                continue
            try:
                origin = _bitbucket_origin(self._git('config', '--local', '--get', 'remote.origin.url', git_dir=root / '.git'))
            except DeliveryError:
                continue
            if origin and origin.lower() == 'https://bitbucket.org/' + _workspace() + '/' + repository:
                return origin + '.git'
        raise GuardRefusal('The delivery repository is not an owner Bitbucket repository in the configured work folders.')

    def _remote(self, repository):
        url = self.remote_resolver(repository)
        if not isinstance(url, str) or not (url.startswith('https://bitbucket.org/' + _workspace() + '/') or url.startswith('file:')):
            raise GuardRefusal('The delivery remote is not an approved owner repository.')
        if urllib.parse.urlsplit(url).username or urllib.parse.urlsplit(url).password:
            raise GuardRefusal('The delivery remote must not embed credentials.')
        return url

    def _remote_heads(self, url, credentials, *branches):
        output = self._git('ls-remote', '--heads', url, *('refs/heads/' + item for item in branches),
                           url=url, credentials=credentials, failure='The remote repository could not be read.')
        heads = {}
        for line in output.splitlines():
            sha, _, ref = line.partition('\t')
            if SHA.fullmatch(sha) and ref.startswith('refs/heads/'):
                heads[ref.removeprefix('refs/heads/')] = sha
        return heads

    def _quarantine(self, repository):
        path = self.root / 'quarantine' / (repository + '.git')
        if _has_symlink(path) or (path.exists() and not (path / 'HEAD').is_file()):
            raise DeliveryError('Delivery quarantine is unavailable.')
        if not path.exists():
            self._git('init', '--bare', '--quiet', '--template=' + (self.root / 'template').as_posix(), str(path),
                      failure='Delivery quarantine could not be created.')
        return path

    def _tree_sizes(self, quarantine, commit):
        sizes = {}
        for record in self._git('ls-tree', '-r', '-l', '-z', '--full-tree', commit, git_dir=quarantine).split('\0'):
            header, _, path = record.partition('\t')
            fields = header.split()
            if path and len(fields) == 4 and fields[1] == 'blob' and fields[3].isdigit():
                sizes[path] = int(fields[3])
        return sizes

    def _gates(self, quarantine, compare, tip):
        """Deletion and secret gates on the net change the push would make to the remote."""
        merge_base = self._git('merge-base', compare, tip, git_dir=quarantine,
                               failure='The pushed branch does not share history with the remote base.').strip()
        if not SHA.fullmatch(merge_base):
            raise GuardRefusal('The pushed branch does not share history with the remote base.')
        diff = ('diff', '--no-ext-diff', '--no-textconv', '--no-color', '--ignore-submodules=none')
        name_status = self._git(*diff, '-M', '--name-status', '-z', merge_base, tip, git_dir=quarantine)
        counts = {}
        for record in self._git(*diff, '--no-renames', '--numstat', '-z', merge_base, tip, git_dir=quarantine).split('\0'):
            fields = record.split('\t', 2)
            if len(fields) == 3:
                counts[fields[2]] = fields[:2]
        before, after = self._tree_sizes(quarantine, merge_base), self._tree_sizes(quarantine, tip)
        # Sized rows (added, deleted, before bytes, after bytes, path) let the guard see emptied/shrunk files.
        numstat = ''.join('\t'.join((*counts[path], str(before[path]), str(after[path]), path)) + '\n'
                          for path in sorted(before.keys() & after.keys() & counts.keys()))
        if commit_deletion_findings(name_status, numstat):
            raise GuardRefusal('Push held: the branch deletes, empties or mostly truncates existing files; the owner must review it.')
        added, current = [], None
        for line in self._git(*diff, '--no-renames', '-U0', merge_base, tip, git_dir=quarantine).splitlines():
            if line.startswith('diff --git '):
                current = []
                added.append(current)
            elif line.startswith('+') and not line.startswith('+++ ') and current is not None:
                current.append(line[1:])
        if any(contains_sensitive_material('\n'.join(lines)) for lines in added):
            raise GuardRefusal('Push held: added lines look like a credential or secret.')

    def push(self, request: dict, *, clone_path: Path, attribution: str) -> dict:
        request = self._validate(request, 'git_push')
        repository, attribution = _repository(request['repository']), _text(attribution, 'attribution', MAX_ATTRIBUTION)
        branch, base = _unprotected(request['branch'], self.patterns), request['base']
        # The request spelled as the refspec a person would type: '+x' or ':x' forms are refused.
        spec = parse_push_refspec(branch + ':' + branch)
        if spec['force'] or spec['delete'] or spec['dst'] != branch:
            raise GuardRefusal('Only a single non-forced branch update is delivered.')
        clone = Path(clone_path)
        if not clone.is_absolute() or _has_symlink(clone) or not (clone / '.git').is_dir() or _has_symlink(clone / '.git'):
            raise GuardRefusal('The agent clone must be a plain local repository.')
        self._prepare()
        url = self._remote(repository)
        credentials = self.credentials()
        quarantine = self._quarantine(repository)
        token = hashlib.sha256(f'{repository}\0{branch}\0{time.time_ns()}\0{os.getpid()}'.encode()).hexdigest()[:24]
        incoming, remote_ref = 'refs/broker/incoming/' + token, 'refs/broker/remote/' + token
        fetch = ('fetch', '--quiet', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head', '--no-auto-gc')
        try:
            # upload-pack in the agent clone only serves objects: no hooks, index,
            # fsmonitor, filters or remotes from that clone participate.
            self._git(*fetch, str(clone / '.git'), 'refs/heads/' + branch + ':' + incoming, git_dir=quarantine, local=True,
                      failure='The agent branch could not be read from its clone.')
            tip = self._git('rev-parse', '--verify', '--quiet', incoming + '^{commit}', git_dir=quarantine).strip()
            heads = self._remote_heads(url, credentials, base, branch)
            if base not in heads:
                raise GuardRefusal('The delivery base branch does not exist on the remote.')
            if heads.get(branch) == tip:
                return self._receipt('git_push', repository + ':' + branch, attribution, sha=tip)
            compare = branch if branch in heads else base
            self._git(*fetch, url, 'refs/heads/' + compare + ':' + remote_ref, git_dir=quarantine, url=url, credentials=credentials,
                      failure='The remote base could not be fetched.')
            self._gates(quarantine, remote_ref, tip)
            refspec = tip + ':refs/heads/' + branch
            push = ('--porcelain', '--no-signed', '--no-follow-tags', '--recurse-submodules=no', url, refspec)
            try:
                output = self._git('push', '--atomic', *push, git_dir=quarantine, url=url, credentials=credentials,
                                   failure='The remote rejected the push.')
            except DeliveryError as error:
                # One refspec is atomic by itself; retry only when the server lacks the capability.
                if b'does not support --atomic' not in getattr(error, 'stderr', b''):
                    raise
                output = self._git('push', *push, git_dir=quarantine, url=url, credentials=credentials,
                                   failure='The remote rejected the push.')
            confirmed = [line.split('\t') for line in output.splitlines()]
            if not any(len(parts) >= 2 and parts[0] in (' ', '*', '=') and parts[1].endswith(':refs/heads/' + branch) for parts in confirmed):
                raise DeliveryError('The remote did not confirm the push.')
            return self._receipt('git_push', repository + ':' + branch, attribution, sha=tip)
        finally:
            for reference in (incoming, remote_ref):
                try:
                    self._git('update-ref', '-d', reference, git_dir=quarantine)
                except DeliveryError:
                    pass

    def protected_refs(self, repositories: list[str]) -> dict:
        """Protected remote heads per repository; INACCESSIBLE without access; None when it could not be read."""
        self._prepare()
        credentials = self.credentials()
        def protected(branch):
            try:
                return is_protected_branch(branch, self.patterns)
            except GuardRefusal:
                # A remote head the strict name rules reject (e.g. non-ASCII) is still matched, never fails the repository.
                from fnmatch import fnmatchcase
                return any(fnmatchcase(branch.lower(), pattern) for pattern in self.patterns)
        def heads(repository):
            try:
                url = self._remote(_repository(repository.lower()))
                return {branch: sha for branch, sha in self._remote_heads(url, credentials, *self.patterns).items() if protected(branch)}
            except DeliveryError as error:
                # The owner's token has no access: the same credential cannot push there either.
                if b'may not have access to this repository' in (getattr(error, 'stderr', b'') or b''):
                    return INACCESSIBLE
                return None
            except GuardRefusal:
                return None
        # Bounded parallel ls-remote keeps a full watch list fast; each call is independent and read-only.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=max(1, min(REFS_WORKERS, len(repositories))), thread_name_prefix='native-refs') as pool:
            snapshot = dict(zip(repositories, pool.map(heads, repositories)))
        for repository in [name for name, value in snapshot.items() if value is None]:
            snapshot[repository] = heads(repository)  # One sequential retry for a transient failure.
        return snapshot

    @staticmethod
    def protected_ref_changes(before: dict, after: dict) -> list[dict]:
        changes = []
        for repository in sorted(set(before or {}) | set(after or {})):
            old, new = (before or {}).get(repository), (after or {}).get(repository)
            if old == new == INACCESSIBLE:
                continue  # Unreachable with the owner's credential before and after: nothing could have moved through it.
            if not isinstance(old, dict) or not isinstance(new, dict):
                changes.append({'repository': repository, 'branch': None, 'before': None, 'after': None, 'change': 'unavailable'})
                continue
            for branch in sorted(set(old) | set(new)):
                if old.get(branch) != new.get(branch):
                    change = 'created' if branch not in old else 'deleted' if branch not in new else 'moved'
                    changes.append({'repository': repository, 'branch': branch, 'before': old.get(branch),
                                    'after': new.get(branch), 'change': change})
        return changes

    # ---- REST -----------------------------------------------------------------
    def _rest(self, method, url, user, token, body=None, *, failure):
        headers = {'Authorization': 'Basic ' + base64.b64encode((user + ':' + token).encode()).decode(),
                   'Accept': 'application/json'}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        try:
            with self.http(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=HTTP_TIMEOUT) as response:
                if response.status not in (200, 201, 202) or response.headers.get_content_type() != 'application/json':
                    raise ValueError
                payload = response.read(MAX_JSON + 1)
                status = response.status
        except (OSError, ValueError, urllib.error.URLError):
            raise DeliveryError(failure) from None
        try:
            if len(payload) > MAX_JSON:
                raise ValueError
            value = json.loads(payload) if payload.strip() else {}
        except (ValueError, RecursionError):
            raise DeliveryError(failure) from None
        if not isinstance(value, dict):
            raise DeliveryError(failure)
        return status, value

    def workspace_repositories(self, *, max_pages=40) -> dict:
        """{slug: updated_on} for every workspace repository the owner credential contributes to (paginated, read-only).

        Bitbucket moves a repository's updated_on on every push or merge, which lets the native watch
        re-read only the repositories that changed instead of every remote on every run.
        """
        credentials = self.credentials()
        base = BITBUCKET_API + _workspace()
        url, slugs = base + '?role=contributor&pagelen=100&fields=next,values.slug,values.updated_on', {}
        for _ in range(max_pages):
            _, value = self._rest('GET', url, credentials['email'], credentials['bitbucket_token'],
                                  failure='The Bitbucket repository listing is unavailable.')
            for item in value.get('values', []) if isinstance(value.get('values'), list) else ():
                slug = item.get('slug') if isinstance(item, dict) else None
                if isinstance(slug, str) and re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}', slug):
                    updated = item.get('updated_on')
                    slugs[slug] = updated[:64] if isinstance(updated, str) and not CONTROL.search(updated) else None
            following = value.get('next')
            if not following:
                return dict(sorted(slugs.items()))
            # Pagination stays on the same API origin and workspace; anything else is refused.
            if not isinstance(following, str) or not following.startswith(base + '?') or CONTROL.search(following):
                raise DeliveryError('The Bitbucket repository listing is unavailable.')
            url = following
        raise DeliveryError('The Bitbucket repository listing is too large.')

    # ---- read-only classification of protected-branch moves -------------------------
    def bitbucket_user(self) -> dict:
        """{'account_id', 'display_name'} of the owner credential's Bitbucket user."""
        credentials = self.credentials()
        _, value = self._rest('GET', 'https://api.bitbucket.org/2.0/user', credentials['email'], credentials['bitbucket_token'],
                              failure='The Bitbucket user is unavailable.')
        return {'account_id': str(value.get('account_id') or ''), 'display_name': str(value.get('display_name') or '')}

    def commit_summary(self, repository: str, sha: str) -> dict:
        """Author, date and first message line of one commit (read-only)."""
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise GuardRefusal('Commit id is invalid.')
        slug = _repository(_text(repository, 'repository', 130).lower())
        credentials = self.credentials()
        _, value = self._rest('GET', BITBUCKET_API + _workspace() + '/' + slug + '/commit/' + sha, credentials['email'],
                              credentials['bitbucket_token'], failure='The commit is unavailable.')
        author = value.get('author') if isinstance(value.get('author'), dict) else {}
        user = author.get('user') if isinstance(author.get('user'), dict) else {}
        return {'author_account_id': str(user.get('account_id') or ''), 'author_name': str(user.get('display_name') or author.get('raw') or '')[:200],
                'date': str(value.get('date') or '')[:40], 'message': str(value.get('message') or '').split('\n', 1)[0][:300]}

    def pull_request_summary(self, repository: str, pr_id: int) -> dict:
        """Author, merger (closed_by) and state of one pull request (read-only)."""
        if type(pr_id) is not int or pr_id <= 0:
            raise GuardRefusal('Pull request id is invalid.')
        slug = _repository(_text(repository, 'repository', 130).lower())
        _, value = self._bitbucket('GET', slug, '/' + str(pr_id), failure='The pull request is unavailable.')
        def person(item):
            item = item if isinstance(item, dict) else {}
            return {'account_id': str(item.get('account_id') or ''), 'display_name': str(item.get('display_name') or '')[:200]}
        return {'state': str(value.get('state') or ''), 'author': person(value.get('author')), 'closed_by': person(value.get('closed_by'))}

    def _bitbucket(self, method, repository, path, body=None, *, failure):
        credentials = self.credentials()
        return self._rest(method, BITBUCKET_API + _workspace() + '/' + repository + '/pullrequests' + path,
                          credentials['email'], credentials['bitbucket_token'], body, failure=failure)

    @staticmethod
    def _pr_url(repository, value, pr_id):
        url = ((value.get('links') or {}).get('html') or {}).get('href')
        expected = 'https://bitbucket.org/' + _workspace() + '/' + repository + '/pull-requests/' + str(pr_id)
        return url if isinstance(url, str) and url.lower().rstrip('/') == expected.lower() else expected

    @staticmethod
    def _pr_branch(value, side):
        name = (((value.get(side) or {}).get('branch') or {}).get('name'))
        if not isinstance(name, str):
            raise DeliveryError('Bitbucket returned an incomplete pull request.')
        return normalize_branch(name)

    def create_pr(self, request: dict, *, attribution: str) -> dict:
        request = self._validate(request, 'pr_create')
        repository, attribution = _repository(request['repository']), _text(attribution, 'attribution', MAX_ATTRIBUTION)
        source, destination = request['source'], _unprotected(request['destination'], self.patterns, 'destination branch')
        title = _text(request['title'], 'title', 255)
        body = {'title': title, 'description': attribution, 'source': {'branch': {'name': source}},
                'destination': {'branch': {'name': destination}}, 'close_source_branch': False}
        _, value = self._bitbucket('POST', repository, '', body, failure='Bitbucket did not create the pull request.')
        pr_id = value.get('id')
        if not isinstance(pr_id, int) or isinstance(pr_id, bool) or pr_id <= 0:
            raise DeliveryError('Bitbucket returned an incomplete pull request.')
        if self._pr_branch(value, 'destination') != destination:
            raise DeliveryError('Bitbucket created the pull request against a different destination; review it.')
        return self._receipt('pr_create', repository + ':' + source + '->' + destination, attribution,
                             url=self._pr_url(repository, value, pr_id), pr=pr_id)

    def merge_pr(self, request: dict, *, attribution: str) -> dict:
        request = self._validate(request, 'pr_merge')
        repository, attribution = _repository(request['repository']), _text(attribution, 'attribution', MAX_ATTRIBUTION)
        pr_id, claimed = request['pr_id'], _unprotected(request['destination'], self.patterns, 'destination branch')
        # Server truth decides: the request's destination is only an expectation.
        _, current = self._bitbucket('GET', repository, '/' + str(pr_id), failure='Bitbucket pull request could not be read.')
        destination = self._pr_branch(current, 'destination')
        if is_protected_branch(destination, self.patterns):
            raise GuardRefusal('The pull request targets a protected branch; the broker never merges into it.')
        if destination != claimed:
            raise GuardRefusal('The pull request destination differs from the request; nothing was merged.')
        if current.get('state') != 'OPEN' or current.get('id') != pr_id:
            raise GuardRefusal('Only an open pull request can be merged.')
        status, merged = self._bitbucket('POST', repository, '/' + str(pr_id) + '/merge',
                                         {'type': 'pullrequest', 'message': 'Merged pull request #' + str(pr_id) + '\n\n' + attribution,
                                          'close_source_branch': False}, failure='Bitbucket did not merge the pull request.')
        evidence = {'url': self._pr_url(repository, current, pr_id), 'pr': pr_id, 'state': 'merge_queued' if status == 202 else 'merged'}
        if status != 202:
            commit = (merged.get('merge_commit') or {}).get('hash')
            if merged.get('state') != 'MERGED' or not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{7,64}', commit):
                raise DeliveryError('Bitbucket did not confirm the merge.')
            evidence['sha'] = commit
        return self._receipt('pr_merge', repository + ':#' + str(pr_id) + '->' + destination, attribution, **evidence)

    @staticmethod
    def _adf(attribution, body):
        def paragraph(text):
            content = []
            for index, line in enumerate(text.split('\n')):
                if index:
                    content.append({'type': 'hardBreak'})
                if line:
                    content.append({'type': 'text', 'text': line})
            return {'type': 'paragraph', 'content': content}
        blocks = re.split(r'\n[ \t]*\n', body.replace('\r\n', '\n').replace('\r', '\n'))
        return {'type': 'doc', 'version': 1,
                'content': [paragraph(attribution)] + [paragraph(block.strip('\n')) for block in blocks if block.strip()]}

    def jira_comment(self, request: dict, *, attribution: str) -> dict:
        request = self._validate(request, 'jira_comment')
        attribution, key = _text(attribution, 'attribution', MAX_ATTRIBUTION), request['issue_key']
        body = _text(request['body'], 'comment', MAX_BODY)
        credentials = self.credentials()
        site = _jira_site()
        _, value = self._rest('POST', site + '/rest/api/3/issue/' + key + '/comment', credentials['email'],
                              credentials['jira_token'], {'body': self._adf(attribution, body)}, failure='Jira did not accept the comment.')
        comment = value.get('id')
        if not isinstance(comment, str) or not re.fullmatch(r'[0-9]{1,20}', comment):
            raise DeliveryError('Jira returned an incomplete comment.')
        return self._receipt('jira_comment', key, attribution, url=site + '/browse/' + key + '?focusedCommentId=' + comment)

    def jenkins_build(self, request: dict, *, attribution: str, session, admission, config=None) -> dict:
        """Use the same durable Jenkins action as the investigation broker."""
        from .service_workflows import ServiceWorkflows, ServiceWorkflowError
        request = self._validate(request, 'jenkins_build')
        options = dict(config or {})
        options['reply_behavior'] = self.preferences
        try:
            source = ServiceWorkflows(options, self.private_dir, admission=admission).start_jenkins_build(
                request['job'], request['params'], session=session, attribution=attribution)
        except ServiceWorkflowError as error:
            raise DeliveryError(str(error)) from None
        return json.loads(source.text)
