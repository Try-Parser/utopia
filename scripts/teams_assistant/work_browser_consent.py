"""Parent-only approval of one freshly correlated native Chrome debugging prompt.

No AI tool, account consent, browser setting, document reader or generic UI
clicker is exposed. The fixed Windows resource independently rechecks ownership
immediately before invoking the exact native Allow/Cancel button.
"""
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import time

from .owned_process import owned_process
from .work_browser_policy import WorkBrowserError

NATIVE_RESOURCE = Path(__file__).with_name('work_browser_consent_native.ps1')
NATIVE_SHA256 = '36c07653c1fa7e02b4647ccdd839c576ebc06b5c64f95125047be9a71a6a193b'
MAX_BYTES = 16384
MAX_BASELINE_AGE = 30
BASELINE_FIELDS = frozenset(('version', 'status', 'complete', 'signed_exact_chrome', 'profile_exact',
    'node_candidates', 'prompt_count', 'allow_count', 'cancel_count', 'checked_epoch', 'parent_created',
    'chrome_pid', 'chrome_created', 'chrome_sha256', 'profile_sha256', 'windows', 'window_keys'))
OBSERVATION_FIELDS = frozenset(('version', 'status', 'request_token', 'prompt_observed', 'complete',
    'chrome_pid', 'chrome_created', 'connector_pid', 'connector_created', 'window', 'scope_sha256',
    'allow_sha256', 'cancel_sha256', 'observed_epoch', 'allow_attempted', 'cancel_attempted',
    'invoke_completed', 'allow_invoked', 'cancel_invoked'))
DIAGNOSTIC_REASONS = frozenset(('metadata_incomplete', 'metadata_deadline', 'metadata_denied',
    'ownership_denied', 'native_failure'))
DIAGNOSTIC_CATEGORIES = frozenset(('none', 'access', 'argument', 'io', 'runtime', 'other'))
DIAGNOSTIC_STAGES = frozenset(('initialization', 'baseline_inventory', 'baseline_scan',
    'ownership_inventory', 'cancel_inventory', 'native_scan', 'pre_invoke_ownership', 'native_invoke'))


def _file(path, maximum=MAX_BYTES):
    path = Path(path).absolute()
    for ancestor in (*reversed(path.parents), path):
        info = ancestor.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
        raise ValueError
    return path


def _system_directory():
    """Ask the OS for its protected system directory, never an environment hint."""
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    api.GetSystemDirectoryW.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    length = api.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer) or len(buffer.value) != length:
        raise OSError
    directory = Path(buffer.value)
    if not directory.is_absolute():
        raise OSError
    return directory


def _system_powershell():
    """Validate only the OS-selected fixed executable, including WinSxS links.

    Windows protects this exact system location. Its legitimate OS hardlinks
    differ from private state/resources, which must still pass strict _file.
    No caller-selected executable or general link-relaxation option exists.
    """
    executable = _system_directory() / 'WindowsPowerShell/v1.0/powershell.exe'
    for ancestor in (*reversed(executable.parents), executable):
        info = ancestor.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise OSError
    info = executable.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 16 * 1024 * 1024:
        raise OSError
    return executable


def _load(path):
    value = json.loads(_file(path).read_bytes().decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError
    return value


def _write(path, value):
    wire = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    if len(wire) > MAX_BYTES:
        raise ValueError
    descriptor, temporary = tempfile.mkstemp(prefix='.consent-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(wire)
        if path.exists():
            _file(path)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _hex(value):
    return isinstance(value, str) and len(value) == 64 and all(char in '0123456789abcdef' for char in value)


def validate_baseline(value, *, now):
    """Pure receipt contract; the native scanner supplies no page text."""
    if (not isinstance(value, dict) or set(value) != BASELINE_FIELDS or type(value.get('version')) is not int
            or value.get('version') != 1 or value.get('status') != 'baseline_clear'
            or value.get('complete') is not True or value.get('signed_exact_chrome') is not True
            or value.get('profile_exact') is not True or value.get('node_candidates') != 0
            or value.get('prompt_count') != 0 or value.get('allow_count') != 0 or value.get('cancel_count') != 0
            or type(value.get('checked_epoch')) not in (int, float)
            or not 0 <= now - value['checked_epoch'] <= MAX_BASELINE_AGE
            or type(value.get('chrome_pid')) is not int or value['chrome_pid'] <= 0
            or type(value.get('chrome_created')) is not int or value['chrome_created'] <= 0
            or not _hex(value.get('chrome_sha256')) or not _hex(value.get('profile_sha256'))
            or not isinstance(value.get('windows'), list) or not 1 <= len(value['windows']) <= 8
            or any(type(handle) is not int or handle <= 0 for handle in value['windows'])
            or len(set(value['windows'])) != len(value['windows'])):
        raise WorkBrowserError('A fresh complete native Chrome debugging baseline is required.')
    if (type(value['parent_created']) is not int or value['parent_created'] <= 0
            or any(type(value[name]) is not int for name in ('node_candidates', 'prompt_count', 'allow_count', 'cancel_count'))
            or not isinstance(value['window_keys'], dict) or set(value['window_keys']) != {str(handle) for handle in value['windows']}
            or not all(_hex(key) for key in value['window_keys'].values())):
        raise WorkBrowserError('The complete native Chrome window identities are required.')
    return value


def validate_observation(value, state):
    if (not isinstance(value, dict) or set(value) != OBSERVATION_FIELDS or type(value.get('version')) is not int
            or value.get('version') != 1
            or value.get('request_token') != state.get('request_token')
            or value.get('chrome_pid') != state['baseline']['chrome_pid']
            or value.get('chrome_created') != state['baseline']['chrome_created']
            or value.get('connector_pid') != state.get('connector_pid')
            or value.get('connector_created') != state.get('connector_created')
            or value.get('prompt_observed') is not True or value.get('complete') is not True
            or value.get('window') not in state['baseline']['windows']
            or not all(_hex(value.get(name)) for name in ('scope_sha256', 'allow_sha256', 'cancel_sha256'))
            or type(value.get('observed_epoch')) not in (int, float)
            or not state['started_epoch'] <= value['observed_epoch'] < state['deadline_epoch']):
        raise WorkBrowserError('The native debugging prompt is not correlated to this attachment.')
    if (any(type(value[name]) is not int for name in ('chrome_pid', 'chrome_created', 'connector_pid', 'connector_created', 'window'))
            or any(type(value[name]) is not bool for name in ('allow_attempted', 'cancel_attempted', 'invoke_completed', 'allow_invoked', 'cancel_invoked'))
            or value['status'] not in ('observed', 'invoked', 'invoke_refused')
            or value['allow_invoked'] and (not value['allow_attempted'] or not value['invoke_completed'])
            or value['cancel_invoked'] and (not value['cancel_attempted'] or not value['invoke_completed'])):
        raise WorkBrowserError('The native debugging result is malformed.')
    return value


def validate_diagnostic(value):
    """Fixed enums only; no exception message, argv, UI name or page content."""
    if (not isinstance(value, dict) or set(value) != {'version', 'status', 'mode', 'stage', 'reason', 'exception_category'}
            or type(value.get('version')) is not int or value['version'] != 1
            or value.get('status') not in ('waiting', 'recovered', 'denied', 'failed')
            or value.get('mode') not in ('baseline', 'watch', 'cancel')
            or value.get('stage') not in DIAGNOSTIC_STAGES or value.get('reason') not in DIAGNOSTIC_REASONS
            or value.get('exception_category') not in DIAGNOSTIC_CATEGORIES):
        raise ValueError
    return value


class _NativeBackend:
    def identity(self, process):
        if os.name != 'nt' or process.poll() is not None:
            raise OSError
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        api.GetProcessTimes.restype = wintypes.BOOL
        if not api.GetProcessTimes(process._handle, ctypes.byref(created), ctypes.byref(exited),
                                   ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError
        return (created.dwHighDateTime << 32) | created.dwLowDateTime

    def run(self, mode, state, receipt, *, timeout, stop=None):
        if (os.name != 'nt' or hashlib.sha256(_file(NATIVE_RESOURCE, 128 * 1024).read_bytes()).hexdigest()
                != NATIVE_SHA256):
            raise OSError
        executable = _system_powershell()
        command = [str(executable), '-NoProfile', '-NonInteractive', '-File', str(NATIVE_RESOURCE),
                   '-Mode', mode, '-State', str(state), '-Receipt', str(receipt)]
        end = time.monotonic() + timeout
        with owned_process(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL) as child:
            while child.poll() is None:
                if stop is not None and stop.wait(.05):
                    return
                if time.monotonic() >= end:
                    raise OSError
                if stop is None:
                    time.sleep(.05)
            if child.returncode != 0:
                raise OSError


class NativeConsentWatcher:
    """Single initial-attachment lifecycle, called only by the trusted parent."""
    def __init__(self, *, profile, command, node_sha256, script_sha256, _backend=None, _clock=time.time):
        try:
            self.profile = Path(profile).absolute()
            expected = Path(os.environ['LOCALAPPDATA']) / 'Google/Chrome/User Data'
            self.command = [str(value) for value in command]
            if (self.profile != expected.absolute() or len(self.command) != 4
                    or self.command[2] != '--profile' or Path(self.command[3]).absolute() != self.profile
                    or not Path(self.command[0]).is_absolute() or not Path(self.command[1]).is_absolute()
                    or Path(self.command[1]).absolute() != Path(__file__).with_name('work_browser_driver.mjs').absolute()
                    or not _hex(node_sha256) or not _hex(script_sha256)):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError):
            raise WorkBrowserError('The native debugging approval ownership contract is invalid.') from None
        self.backend, self.clock = _backend or _NativeBackend(), _clock
        self.temp = tempfile.TemporaryDirectory(prefix='utopia-native-debug-')
        self.root = Path(self.temp.name)
        self.path, self.receipt = self.root / 'state.json', self.root / 'native.json'
        self.diagnostic = Path(str(self.receipt) + '.diagnostic')
        self.state = {'version': 1, 'phase': 'baseline', 'profile': str(self.profile),
                      'command': self.command, 'node_sha256': node_sha256, 'script_sha256': script_sha256,
                      'parent_pid': os.getpid(), 'request_token': os.urandom(32).hex()}
        self.stop_event = threading.Event()
        self.thread = self.process = None
        self.closed = self.stopped = self.attached = self.cleanup_attempted = False
        self.flags = {'native_debug_baseline_clear': False, 'native_debug_prompt_observed': False,
            'native_debug_allow_invoked': False, 'native_debug_cancel_invoked': False,
            'native_debug_allow_attempted': False, 'native_debug_cancel_attempted': False,
            'native_debug_outcome_unknown': False,
            'native_debug_attachment_confirmed': False, 'native_debug_watcher_stopped': False,
            'native_debug_helper_failed': False, 'native_debug_account_consent_invoked': False,
            'native_debug_global_setting_changed': False, 'native_debug_owner_content_read': False,
            'native_debug_resource_sha256': NATIVE_SHA256}
        self.flags.update(('native_debug_reason_' + reason, False) for reason in DIAGNOSTIC_REASONS)
        self.flags.update(('native_debug_exception_' + category, False) for category in DIAGNOSTIC_CATEGORIES - {'none'})

    def _diagnostic(self):
        if not self.diagnostic.exists():
            return
        try:
            value = validate_diagnostic(_load(self.diagnostic))
            self.flags['native_debug_reason_' + value['reason']] = True
            if value['exception_category'] != 'none':
                self.flags['native_debug_exception_' + value['exception_category']] = True
            if value['status'] in ('denied', 'failed'):
                self.flags['native_debug_helper_failed'] = True
        except (OSError, ValueError, KeyError, TypeError):
            self.flags['native_debug_helper_failed'] = True

    def capture_baseline(self):
        if self.closed or self.stopped or 'baseline' in self.state:
            raise WorkBrowserError('The initial debugging approval baseline cannot be reused.')
        try:
            _write(self.path, self.state)
            self.backend.run('baseline', self.path, self.receipt, timeout=15)
            baseline = validate_baseline(_load(self.receipt), now=self.clock())
            self.state['baseline'] = baseline
            self.flags['native_debug_baseline_clear'] = True
            return self.evidence()
        except (OSError, ValueError, KeyError, TypeError):
            self.flags['native_debug_helper_failed'] = True
            raise WorkBrowserError('A fresh complete native Chrome debugging baseline is unavailable.') from None
        finally:
            self._diagnostic()

    def arm(self, *, process, parent_pid, timeout=40):
        if (self.closed or self.stopped or self.process is not None or parent_pid != os.getpid()
                or type(timeout) not in (int, float) or not 1 <= timeout <= 40 or 'baseline' not in self.state):
            raise WorkBrowserError('Only the initial owned attachment can arm native approval.')
        validate_baseline(self.state['baseline'], now=self.clock())
        if process.poll() is not None:
            raise WorkBrowserError('The owned debugging connector is not alive.')
        created = self.backend.identity(process)
        started = self.clock()
        if type(created) is not int or created <= 0 or type(process.pid) is not int or process.pid <= 0:
            raise WorkBrowserError('The owned debugging connector identity is unavailable.')
        self.process = process
        self.state.update(phase='pending', connector_pid=process.pid, connector_created=created,
                          started_epoch=started, deadline_epoch=started + timeout)
        _write(self.path, self.state)
        def watch():
            try:
                self.backend.run('watch', self.path, self.receipt, timeout=timeout + 5, stop=self.stop_event)
            except (OSError, ValueError):
                self.flags['native_debug_helper_failed'] = True
            finally:
                self._diagnostic()
        self.thread = threading.Thread(target=watch, daemon=True)
        self.thread.start()

    def _observation(self):
        if not self.receipt.exists() or self.process is None:
            return None
        try:
            value = validate_observation(_load(self.receipt), self.state)
            self.flags['native_debug_prompt_observed'] = True
            self.flags['native_debug_allow_invoked'] |= value.get('allow_invoked') is True
            self.flags['native_debug_cancel_invoked'] |= value.get('cancel_invoked') is True
            self.flags['native_debug_allow_attempted'] |= value['allow_attempted']
            self.flags['native_debug_cancel_attempted'] |= value['cancel_attempted']
            self.flags['native_debug_outcome_unknown'] |= (value['allow_attempted'] or value['cancel_attempted']) and not value['invoke_completed']
            return value
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def stop(self, *, attached):
        if type(attached) is not bool or attached and self.process is None:
            raise WorkBrowserError('Attachment confirmation must come from the actual connector response.')
        if self.closed or self.stopped:
            return
        self.attached = attached is True
        self.stopped = True
        self.state['phase'] = 'attached' if self.attached else 'failed'
        _write(self.path, self.state)
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=4)
            if self.thread.is_alive():
                self.flags['native_debug_helper_failed'] = True
                raise WorkBrowserError('The native debugging approval watcher did not stop.')
        self._observation()
        self.flags['native_debug_attachment_confirmed'] = self.attached
        self.flags['native_debug_watcher_stopped'] = True

    def cancel_failed_owned_prompt(self):
        if self.closed or self.cleanup_attempted or self.attached:
            return False
        self.cleanup_attempted = True
        if (not self.stopped or self.process is None or self.process.poll() is None
                or self._observation() is None or self.thread is not None and self.thread.is_alive()):
            return False
        try:
            self.state['observed'] = self._observation()
            _write(self.path, self.state)
            self.backend.run('cancel', self.path, self.receipt, timeout=15)
            self._observation()
            return self.flags['native_debug_cancel_invoked']
        except (OSError, ValueError, KeyError, TypeError):
            self.flags['native_debug_helper_failed'] = True
            return False
        finally:
            self._diagnostic()

    def evidence(self):
        return dict(self.flags)

    def close(self):
        if self.closed:
            return
        if not self.stopped:
            self.stop(attached=False)
        if self.thread is not None and self.thread.is_alive():
            raise WorkBrowserError('The native debugging approval watcher is still active.')
        self.closed = True
        self.temp.cleanup()
