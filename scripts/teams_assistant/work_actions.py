"""Owner-enabled local edits and isolated Python checks for the work broker.

Model input never chooses permissions, approved roots, an image, a host command
or container isolation. Check output is intentionally suppressed: project tests
can print any mounted material, so their text is not an evidence channel.
"""
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
import tempfile
import threading
import time

from .knowledge import Source, _eligible, _has_symlink, _read_file, EXCLUDED_PARTS
from .owned_process import owned_process
from .action_state import ActionSession, unfinished_checks, finish_check_recovery, pending_check_count
from .privacy import contains_sensitive_configuration, contains_sensitive_material
from .work_activity import PRIVATE_PARTS, PRIVATE_TEXT


MAX_FILE_BYTES = 128 * 1024
MAX_TREE_BYTES = 4 * 1024 * 1024
MAX_TREE_FILES = 1200
MAX_VISITED = 3000
COPY_SECONDS = 5
CHECK_SECONDS = 60
CHECK_IMAGE = 'ai-department-tooling'
_EDIT_LOCK = threading.Lock()
_TRUSTED_APPLICATION_ROOT = Path(__file__).resolve().parents[2]
_BOUNDARY_NAME = re.compile(r'(?:auth|security|permission|credential|secret|config|settings|policy|sandbox|gateway|work_actions)', re.I)
_BUILD_NAMES = {'dockerfile', 'makefile', 'pom.xml', 'package.json', 'pyproject.toml',
                'setup.py', 'setup.cfg', 'conftest.py', 'manage.py'}
_BOUNDARY_PARTS = {'teams_assistant', 'skills', 'agents', '.github', '.gitlab', 'ci', 'infra',
                   'infrastructure', 'deployment', 'deploy', 'migrations', 'liquibase'}


class ActionError(ValueError):
    """A fixed non-secret action error safe for the local broker response."""


def _relative(value, *, edit=False):
    if (not isinstance(value, str) or not value or len(value) > 1024
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
            or any(part in ('', '.', '..') or part.startswith('.') for part in value.split('/'))
            or not _eligible(value)):
        raise ActionError('This is not an eligible work-file path.')
    parts = PurePosixPath(value).parts
    if any(part.lower() in PRIVATE_PARTS for part in parts):
        raise ActionError('Private work-file paths are unavailable.')
    if edit and (any(part.lower() in _BOUNDARY_PARTS for part in parts)
                 or _BOUNDARY_NAME.search(value)
                 or parts[-1].lower() in _BUILD_NAMES
                 or parts[-1].lower().startswith(('requirements', 'compose', 'docker-compose', 'build.'))):
        raise ActionError('Build, agent and security-boundary files are not editable here.')
    return parts


def _identity(path):
    info = path.stat(follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
            or _has_symlink(path)):
        raise ActionError('Linked or nonregular work files are unavailable.')
    return info


def _safe_contents(data):
    try:
        text = data.decode('utf-8')
    except UnicodeError:
        raise ActionError('Only UTF-8 text work files are supported.') from None
    if ('\x00' in text or contains_sensitive_material(text)
            or contains_sensitive_configuration(text) or PRIVATE_TEXT.search(text)):
        raise ActionError('Sensitive or binary work files are unavailable.')
    return text


def _process(command, *, env, timeout):
    lookup = '--format' in command
    with owned_process(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if lookup else subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, env=env) as child:
        if lookup:
            # This fixed exact-name lookup prints at most one generated name;
            # neither project code nor model input supplies its output format.
            output, _ = child.communicate(timeout=timeout)
            if len(output) > 256:
                raise ActionError('The exact owned-container lookup exceeded its limit.')
            return subprocess.CompletedProcess(command, child.returncode, output)
        return child.wait(timeout=timeout)


def _environment():
    # No provider token, connector setting, home, Docker context or proxy env.
    return {key: os.environ[key] for key in ('PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP') if key in os.environ}


def _cleanup_owned(prefix, name, runner):
    try:
        if runner([*prefix, 'rm', '-f', name], env=_environment(), timeout=10) == 0:
            return True
        # --rm may already have removed it. A successful filtered exact-name
        # lookup with empty output proves absence; daemon/API failure does not.
        result = runner([*prefix, 'ps', '--all', '--filter', 'name=^/' + name + '$',
                         '--format', '{{.Names}}'], env=_environment(), timeout=10)
        return (isinstance(result, subprocess.CompletedProcess) and result.returncode == 0
                and result.stdout in (b'', '', b'\n', '\n'))
    except (OSError, subprocess.TimeoutExpired, ActionError):
        return False


def recover_owned_checks(private_dir, *, runner=None):
    """Clean only exact durable owned names; never enumerate/prune other work."""
    run = runner or _process
    entries = unfinished_checks(private_dir)
    recovered = 0
    with tempfile.TemporaryDirectory(prefix='utopia-check-recovery-') as temporary:
        for entry in entries:
            prefix = ['docker', '--config', temporary, '--host', entry['endpoint']]
            if _cleanup_owned(prefix, entry['name'], run):
                finish_check_recovery(private_dir, entry['request'], entry['ordinal'])
                recovered += 1
    return {'recovered': recovered, 'pending': pending_check_count(private_dir)}


class WorkspaceActions:
    def __init__(self, config, *, session=None, runner=None):
        if not isinstance(config, dict):
            raise ActionError('Local action permissions are invalid.')
        preferences = config.get('reply_behavior', {})
        if not isinstance(preferences, dict):
            raise ActionError('Local action permissions are invalid.')
        self._enabled = {name: preferences.get(name) is True for name in ('code_edits', 'project_checks')}
        folders = preferences.get('work_folders', [])
        if not isinstance(folders, list) or len(folders) > 20 or any(not isinstance(item, str) for item in folders):
            raise ActionError('Explicit work folders are required for local actions.')
        self._folders = tuple(folders)
        self.session = session
        self.runner = runner or _process

    def status(self):
        return {**self._enabled, 'explicit_work_folders': bool(self._folders),
                'checks': 'isolated_python_unittest', 'host_shell': False}

    def _root(self, workspace_root, permission):
        if not self._enabled[permission]:
            raise ActionError('The owner has not enabled this local action.')
        if not isinstance(self.session, ActionSession) or not self.session.active:
            raise ActionError('This action requires a fresh durable incoming-message attempt; replay is held.')
        try:
            root = Path(workspace_root)
            if (not root.is_absolute() or '..' in root.parts or _has_symlink(root)
                    or not root.is_dir() or root.resolve() != root.absolute()):
                raise ValueError()
            for value in self._folders:
                allowed = Path(value)
                if (allowed.is_absolute() and '..' not in allowed.parts and allowed.is_dir()
                        and not _has_symlink(allowed) and root.is_relative_to(allowed.resolve())):
                    return root
        except (OSError, TypeError, ValueError):
            pass
        raise ActionError('The workspace is outside the owner-selected work folders.')

    def edit(self, workspace_root, path, expected_sha256, old_text, new_text):
        root = self._root(workspace_root, 'code_edits')
        parts = _relative(path, edit=True)
        if (not isinstance(expected_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_sha256)
                or not isinstance(old_text, str) or not old_text
                or not isinstance(new_text, str) or old_text == new_text):
            raise ActionError('An exact hash and nonempty distinct replacement are required.')
        try:
            if len(old_text.encode('utf-8')) > MAX_FILE_BYTES or len(new_text.encode('utf-8')) > MAX_FILE_BYTES:
                raise ActionError('The replacement exceeds the work-file limit.')
            _safe_contents(new_text.encode('utf-8'))
        except UnicodeError:
            raise ActionError('The replacement is not valid UTF-8 text.') from None
        target = root.joinpath(*parts)
        if target.resolve().is_relative_to(_TRUSTED_APPLICATION_ROOT):
            raise ActionError('The running assistant source and installation are not editable through Teams.')
        temporary = None
        attempt = None
        with _EDIT_LOCK:
            try:
                before = _identity(target)
                original = _read_file(target, root, MAX_FILE_BYTES)
                digest = hashlib.sha256(original).hexdigest()
                text = _safe_contents(original)
                if digest != expected_sha256 or text.count(old_text) != 1:
                    raise ActionError('The file changed or the exact replacement is not unique; read it again.')
                updated = text.replace(old_text, new_text, 1).encode('utf-8')
                if len(updated) > MAX_FILE_BYTES:
                    raise ActionError('The edited work file exceeds the size limit.')
                _safe_contents(updated)
                after = hashlib.sha256(updated).hexdigest()
                attempt = self.session.begin('edit', {
                    'target': hashlib.sha256(str(target.resolve()).encode('utf-8')).hexdigest(),
                    'before': digest, 'after': after})
                # Same-directory temporary file makes the eventual replacement
                # atomic. Recheck links, file identity and hash immediately before
                # replacing to reject observed competing edits.
                with tempfile.NamedTemporaryFile(prefix='.utopia-edit-', dir=target.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(updated)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, stat.S_IMODE(before.st_mode))
                current = _identity(target)
                if ((before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)
                        or _has_symlink(target.parent)
                        or not target.resolve().is_relative_to(root)
                        or hashlib.sha256(_read_file(target, root, MAX_FILE_BYTES)).hexdigest() != digest):
                    raise ActionError('The work file changed before replacement; no edit was applied.')
                os.replace(temporary, target)
                temporary = None
            except ActionError:
                if attempt is not None:
                    self.session.hold(attempt)
                raise
            except (OSError, ValueError):
                if attempt is not None:
                    self.session.hold(attempt)
                raise ActionError('The local work-file edit could not be applied.') from None
            finally:
                if temporary is not None:
                    try: temporary.unlink()
                    except OSError: pass
        receipt_id = hashlib.sha256((self.session.request + str(attempt) + str(target.resolve()) + after).encode('utf-8')).hexdigest()[:24]
        receipt = Source('action-edit-' + receipt_id, 'Local file edited: ' + path[:180],
                      'Applied one exact replacement to an existing owner-approved local work file. '
                      'Before SHA-256: ' + digest + '. After SHA-256: ' + after + '. '
                      'This does not mean committed, tested, merged or deployed.', '', 'action')
        self.session.complete(attempt, receipt)
        return receipt

    def _copy(self, root, destination):
        files = total = visited = omitted = 0
        deadline = time.monotonic() + COPY_SECONDS
        partial = False
        for directory, names, leaves in os.walk(root, followlinks=False):
            names[:] = sorted(name for name in names if not name.startswith('.')
                              and name.lower() not in PRIVATE_PARTS | EXCLUDED_PARTS
                              and not _has_symlink(Path(directory) / name))
            visited += len(names)
            for name in sorted(leaves):
                visited += 1
                if visited > MAX_VISITED or time.monotonic() > deadline or files >= MAX_TREE_FILES:
                    partial = True
                    break
                source = Path(directory) / name
                relative = source.relative_to(root).as_posix()
                try:
                    _relative(relative)
                    _identity(source)
                    data = _read_file(source, root, MAX_FILE_BYTES)
                    _safe_contents(data)
                except (ActionError, OSError, ValueError):
                    omitted += 1
                    continue
                if total + len(data) > MAX_TREE_BYTES:
                    partial = True
                    break
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                os.chmod(target, 0o644)
                files += 1
                total += len(data)
            if partial:
                break
        return files, total, omitted, partial

    def run_checks(self, workspace_root):
        root = self._root(workspace_root, 'project_checks')
        # Serial broker delivery admits no new container while any earlier
        # message still owns an unresolved one. Reconcile before reserving this
        # check, so its own pending marker cannot be mistaken for older work.
        if pending_check_count(self.session.private_dir):
            recovery = recover_owned_checks(self.session.private_dir, runner=self.runner)
            if recovery['pending']:
                raise ActionError('An earlier owned check container still needs cleanup; new checks are held.')
        with tempfile.TemporaryDirectory(prefix='utopia-checks-') as temporary:
            base = Path(temporary)
            project = base / 'project'
            project.mkdir(mode=0o755)
            client = base / 'docker-client'
            client.mkdir()
            files, total, omitted, partial = self._copy(root, project)
            if not any((project / 'tests').glob('test*.py')):
                raise ActionError('No supported Python unittest test files remain in the sanitized snapshot.')
            if ',' in str(project):
                raise ActionError('The temporary check path cannot be mounted safely.')
            name = 'utopia-check-' + secrets.token_hex(12)
            # The CLI gets a new empty configuration and a fixed local engine.
            # Neither inherited Docker context nor model arguments select a host.
            endpoint = ('npipe:////./pipe/dockerDesktopLinuxEngine' if os.name == 'nt'
                        else 'unix:///var/run/docker.sock')
            attempt = self.session.begin('check', {'name': name, 'endpoint': endpoint})
            prefix = ['docker', '--config', str(client), '--host', endpoint]
            command = [*prefix, 'run', '--rm', '--name', name, '--pull=never', '--network', 'none', '--log-driver', 'none',
                       '--read-only', '--user', '65534:65534', '--cap-drop', 'ALL',
                       '--security-opt', 'no-new-privileges', '--memory', '512m', '--cpus', '1',
                       '--pids-limit', '128', '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m',
                       '--mount', 'type=bind,source=' + str(project) + ',target=/project,readonly',
                       '--workdir', '/project', '--env', 'PYTHONDONTWRITEBYTECODE=1',
                       CHECK_IMAGE, 'python', '-m', 'unittest', 'discover', '-s', 'tests']
            outcome = None
            execution_error = None
            cleanup_ok = False
            try:
                outcome = self.runner(command, env=_environment(), timeout=CHECK_SECONDS)
                if type(outcome) is not int:
                    raise ActionError('The isolated check runner returned an invalid outcome.')
            except (OSError, subprocess.TimeoutExpired, ActionError) as error:
                execution_error = error
            finally:
                cleanup_ok = _cleanup_owned(prefix, name, self.runner)
            if not cleanup_ok:
                self.session.hold(attempt)
                raise ActionError('The owned check container cleanup could not be confirmed.')
            if execution_error is not None:
                self.session.hold(attempt, cleanup_confirmed=True)
                raise ActionError('The isolated check could not finish; its owned container was removed.') from None
            if outcome in (125, 126, 127):
                self.session.hold(attempt, cleanup_confirmed=True)
                raise ActionError('The local Docker engine or approved Python check image is unavailable.')
        identity = hashlib.sha256((name + str(outcome)).encode('ascii')).hexdigest()[:24]
        receipt = Source('action-check-' + identity, 'Isolated Python unittest result',
                      'Fixed Python unittest discovery exited with code ' + str(outcome) + ' on a sanitized read-only '
                      'snapshot (' + str(files) + ' files, ' + str(total) + ' bytes; ' + str(omitted) + ' files omitted; '
                      'copy truncated: ' + str(partial).lower() + '). Network disabled; output withheld. '
                      'This is a Python-only isolated check, not the complete project development environment '
                      'and not proof of deployment or of checks outside this snapshot.', '', 'action')
        self.session.complete(attempt, receipt)
        return receipt
