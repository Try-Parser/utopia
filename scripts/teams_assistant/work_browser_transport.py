"""Bounded parent-owned transport to the bundled fixed owned-target CDP driver.

No download, shell expansion, browser launch, profile copy or model-supplied
command. The child attaches the existing explicit Chrome profile. Protocol and
browser output are transient, never emitted in diagnostics or logs.
"""
from contextlib import ExitStack
import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import stat
import subprocess
import threading
import time
from urllib.parse import urlsplit, parse_qsl

from . import org_profile
from .knowledge import _has_symlink
from .owned_process import owned_process
from .work_browser_policy import WorkBrowserError

JENKINS_JOB_QUERY = '/api/json?tree=fullName,buildable,property[parameterDefinitions[name,type,choices,required,minValue,maxValue,defaultParameterValue[value]]]'
JENKINS_QUEUE_QUERY = '/api/json?tree=id,cancelled,task[fullName],executable[number,url]'
JENKINS_BUILD_QUERY = '/api/json?tree=number,url,building,result,duration,description,actions[causes[shortDescription,note]]'


def jenkins_request(method, url, body=None):
    """Exact parent service API operations on the configured controller; never a model-selected URL gateway."""
    origin = org_profile.active().jenkins_browser_origin
    if not isinstance(url, str) or not origin:
        raise WorkBrowserError('The Jenkins API request is outside its fixed scope.')
    parsed = urlsplit(url)
    if (not url.startswith(origin + '/')
            or parsed.scheme != 'https' or parsed.netloc != urlsplit(origin).netloc
            or parsed.fragment or parsed.username or parsed.password or '\\' in url
            or any(ord(c) < 33 or ord(c) > 126 for c in url)):
        raise WorkBrowserError('The Jenkins API request is outside its fixed scope.')
    path = parsed.path + ('?' + parsed.query if parsed.query else '')
    job = r'(?:/job/[A-Za-z0-9_.-]{1,100}){1,6}'
    valid = False
    if method == 'GET' and body is None:
        valid = (path.endswith(JENKINS_JOB_QUERY) and re.fullmatch(job, path[:-len(JENKINS_JOB_QUERY)])) or (
            path.endswith(JENKINS_QUEUE_QUERY) and re.fullmatch(r'/queue/item/[1-9][0-9]{0,14}', path[:-len(JENKINS_QUEUE_QUERY)])) or (
            path.endswith(JENKINS_BUILD_QUERY) and re.fullmatch(job + r'/[1-9][0-9]{0,14}', path[:-len(JENKINS_BUILD_QUERY)]))
    elif method == 'POST' and isinstance(body, bytes) and len(body) <= 32768:
        from .privacy import contains_sensitive_material, contains_sensitive_configuration
        try:
            text = body.decode('ascii')
            params = parse_qsl(text, keep_blank_values=True, max_num_fields=51, strict_parsing=bool(text))
            annotation = re.fullmatch(job + r'/[1-9][0-9]{0,14}/submitDescription', path)
            valid = ((re.fullmatch(job + r'/(?:build|buildWithParameters)', path)
                      or annotation and len(params) == 1 and params[0][0] == 'description' and len(params[0][1]) <= 12000)
                     and len({name for name, _ in params}) == len(params)
                     and not contains_sensitive_material(json.dumps(params))
                     and not contains_sensitive_configuration(json.dumps(params)))
        except (UnicodeError, ValueError):
            valid = False
    if not valid or '..' in path or '%' in path:
        raise WorkBrowserError('The Jenkins API request is outside its fixed scope.')
    return {'method': method, 'path': path, **({'body': body.decode('ascii')} if method == 'POST' else {})}


class JenkinsBrowserTransport:
    """Parent-only fixed API bridge using the existing signed-in Chrome account."""
    def __init__(self, *, admission=None, read_admission=None, factory=None):
        self.admission = admission
        self.read_admission = read_admission
        self.factory = factory or ChromeMCP

    def _admit(self, *, read=False):
        callback = (self.read_admission or self.admission) if read else self.admission
        if not callable(callback):
            raise WorkBrowserError('Current action admission is required before opening the Jenkins account session.')
        try:
            callback()
        except Exception:
            raise WorkBrowserError('Current requester admission is unavailable; no Jenkins API action was sent.') from None

    def __call__(self, method, url, *, headers, body, timeout):
        request = jenkins_request(method, url, body)
        if not isinstance(headers, dict) or any(name.lower() not in ('accept', 'content-type') for name in headers):
            raise WorkBrowserError('Jenkins account headers stay in the parent browser session.')
        self._admit(read=method == 'GET')
        client = self.factory()
        entered = False
        retained_headers = None
        post_state = 'none'
        try:
            client.__enter__()
            entered = True
            if method == 'POST':
                prepared = client.rpc('jenkins_api', {'method': 'PREPARE', 'path': '/crumbIssuer/api/json'}, timeout=40)
                value = (prepared.get('structuredContent') or {}).get('jenkins_response', {})
                if not isinstance(value, dict) or type(value.get('status')) is not int:
                    raise WorkBrowserError('Jenkins account preparation was not confirmed.')
                if value['status'] != 204:
                    return int(value.get('status', 0)), {}, b''
                self._admit()  # After account/crumb preparation, immediately before the POST.
            try:
                if method == 'POST':
                    post_state = 'unknown'
                result = client.rpc('jenkins_api', request, timeout=40)
            except WorkBrowserError as error:
                if method == 'POST' and not getattr(error, 'effect_proven', False):
                    error.effect_state = 'unknown'
                if method == 'POST':
                    post_state = error.effect_state
                raise
            value = (result.get('structuredContent') or {}).get('jenkins_response')
            if (not isinstance(value, dict) or type(value.get('status')) is not int
                    or not 0 <= value['status'] <= 599 or not isinstance(value.get('body_base64'), str)):
                raise WorkBrowserError('The fixed Jenkins API response is unavailable.', effect_state='unknown' if method == 'POST' else 'none')
            annotation_readback = (method == 'POST' and request['path'].endswith('/submitDescription')
                and value['status'] == 0 and value.get('effect_state') == 'unknown'
                and value.get('annotation_readback_required') is True and value['body_base64'] == '')
            if (value['status'] == 0 or value.get('effect_state') == 'unknown') and not annotation_readback:
                raise WorkBrowserError('The Jenkins API operation did not return a confirmed result.',
                    code='operation_unconfirmed', effect_state='unknown' if method == 'POST' else 'none')
            if method == 'POST' and 400 <= value['status'] < 500 and value['status'] not in (408, 429):
                post_state = 'none'
            raw = base64.b64decode(value['body_base64'], validate=True)
            if len(raw) > 65536:
                raise WorkBrowserError('The fixed Jenkins API response exceeded its limit.')
            location = value.get('location', '')
            origin = org_profile.active().jenkins_browser_origin
            safe_headers = {'location': location} if (isinstance(location, str) and origin
                and re.fullmatch(re.escape(origin) + r'/queue/item/[1-9][0-9]{0,14}/', location)) else {}
            if annotation_readback:
                safe_headers = {'x-jenkins-annotation-readback': 'required'}
            if method == 'POST' and request['path'].endswith('/submitDescription') and isinstance(location, str) and location:
                expected = origin + request['path'][:-len('submitDescription')]
                from urllib.parse import urljoin
                if urljoin(expected, location) == expected:
                    safe_headers['location'] = expected
            if method == 'POST' and (annotation_readback or 200 <= value['status'] < 300 and safe_headers):
                retained_headers = safe_headers
            return value['status'], safe_headers, raw
        finally:
            if entered:
                try:
                    client.__exit__(None, None, None)
                    proof = client.evidence()
                except (OSError, ValueError):
                    proof = {}
                if proof.get('driver_cleanup_confirmed') is not True or proof.get('owned_targets_remaining') != 0:
                    if retained_headers is not None:
                        retained_headers['x-owned-cleanup-confirmed'] = 'false'
                    else:
                        raise WorkBrowserError('Jenkins owned-tab cleanup is unconfirmed.',
                                               effect_state=post_state)


ENTRY_SHA256 = '104bb783f17a8feb40a02a1e9430739cc31c89e838bed94bacbfc67c5e4474fb'
MAX_WIRE = 256 * 1024
MAX_RPC = 1024
FIRST_ATTACHMENT_SECONDS = 40
REQUIRED = frozenset(('list_pages', 'new_page', 'navigate_page', 'take_snapshot',
                      'click', 'fill', 'press_key', 'wait_for', 'close_page'))
ERROR_MESSAGES = {
    'operation_unconfirmed': 'The fixed owned-target browser operation did not complete.',
    'navigation_readiness_deadline': 'The owned page did not publish an approved destination before its navigation deadline; its outcome is unconfirmed.',
    'url_denied': 'The owned page did not meet the approved work URL policy; browser work was stopped.',
    'owned_target_closed': 'The owned work page closed before verification could continue.',
    'unknown_target_effect': 'Browser target ownership became uncertain; browser work was stopped.',
    'navigation_failed': 'The owned page navigation did not complete; its outcome is unconfirmed.',
    'cdp_deadline': 'The owned browser command reached its deadline; its outcome is unconfirmed.',
    'element_changed': 'The page element changed; take a fresh owned-tab snapshot before continuing.',
    'protected_control': 'The selected control is outside the approved browser scope; no input was sent.',
    'element_not_visible': 'The selected element is not visible; no input was sent.',
    'text_deadline': 'The requested text was not observed before the bounded wait ended.',
}


def _error_code(result):
    structured = result.get('structuredContent')
    code = structured.get('error_code') if isinstance(structured, dict) else None
    return code if isinstance(code, str) and code in ERROR_MESSAGES else 'operation_unconfirmed'


def _error_message(result):
    return ERROR_MESSAGES[_error_code(result)]


@dataclass(frozen=True)
class Installation:
    node: Path
    entrypoint: Path
    profile: Path


def _installed_node(executable):
    """Resolve only the selected installed executable, including NVM aliases."""
    try:
        selected = Path(executable)
        if not selected.is_absolute():
            raise ValueError
        physical = selected.resolve(strict=True)
        info = physical.stat(follow_symlinks=False)
        if (not physical.is_absolute() or _has_symlink(physical) or not stat.S_ISREG(info.st_mode)
                or not 0 < info.st_size <= 128 * 1024 * 1024):
            raise ValueError
        return physical
    except (OSError, RuntimeError, TypeError, ValueError):
        raise WorkBrowserError('The installed owned work-browser executable is unavailable.') from None


def discover(*, local_appdata=None, node=None, driver=None):
    """Inspect fixed installation metadata only; absent/unreviewed code is unavailable."""
    local = Path(local_appdata or os.environ.get('LOCALAPPDATA', ''))
    executable = node or shutil.which('node.exe' if os.name == 'nt' else 'node')
    if not local.is_absolute() or not executable or not Path(executable).is_absolute():
        raise WorkBrowserError('The installed owned work-browser connector is unavailable.')
    executable = _installed_node(executable)
    profile = local / 'Google/Chrome/User Data'
    if not profile.is_dir() or _has_symlink(profile) or not (profile / 'DevToolsActivePort').is_file():
        raise WorkBrowserError('The existing Chrome remote-debugging profile is unavailable.')
    entry = Path(driver) if driver is not None else Path(__file__).with_name('work_browser_driver.mjs')
    try:
        if (entry.is_file() and not _has_symlink(entry) and entry.stat().st_size < 1024 * 1024
                and hashlib.sha256(entry.read_bytes()).hexdigest() == ENTRY_SHA256):
            return Installation(executable, entry, profile)
    except OSError:
        pass
    raise WorkBrowserError('The installed owned work-browser connector is unavailable.')


def available():
    try:
        discover()
        return True
    except (OSError, ValueError):
        return False


class ChromeMCP:
    """Fixed MCP-shaped parent protocol; the child never bootstraps owner pages."""
    def __init__(self, installation=None, *, clock=time.monotonic, consent_factory=None):
        self.installation = installation
        self.clock = clock
        self.process = None
        self._stack = None
        self._serial = 0
        self._messages = queue.Queue(maxsize=64)
        self._failed = threading.Event()
        self._readers = []
        self.schemas = {}
        self.consent_factory = consent_factory
        self._consent = None
        self._attaching = self._attached = False
        self.last_proof = {}
        self.last_error_code = None
        self.cleanup_confirmed = False

    def __enter__(self):
        install = self.installation or discover()
        # Preserve the same physical identity through argv, hash and the native
        # process check, including callers supplying a pre-discovered install.
        install = Installation(_installed_node(install.node), install.entrypoint, install.profile)
        # Revalidate the entry at execution, not only at provider selection.
        if hashlib.sha256(install.entrypoint.read_bytes()).hexdigest() != ENTRY_SHA256:
            raise WorkBrowserError('The installed browser connector changed; verification is required.')
        command = [str(install.node), str(install.entrypoint), '--profile', str(install.profile)]
        environment = {key: value for key, value in os.environ.items() if key.upper() in
                       {'PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'USERPROFILE', 'HOME',
                        'LOCALAPPDATA', 'APPDATA', 'TEMP', 'TMP'}}
        environment.update(CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS='1', NO_COLOR='1',
                           **org_profile.active().browser_scope_environment())  # The driver's exact admitted scope.
        self._stack = ExitStack()
        try:
            consent_factory = self.consent_factory
            if consent_factory is None and os.name == 'nt':
                from .work_browser_consent import NativeConsentWatcher
                consent_factory = NativeConsentWatcher
            if consent_factory is not None:
                self._consent = consent_factory(profile=install.profile, command=command,
                    node_sha256=hashlib.sha256(install.node.read_bytes()).hexdigest(), script_sha256=ENTRY_SHA256)
                self._consent.capture_baseline()
            self.process = self._stack.enter_context(owned_process(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd=str(install.entrypoint.parent), env=environment, bufsize=0))
            self._readers = [threading.Thread(target=self._read, args=(self.process.stdout, True), daemon=True),
                             threading.Thread(target=self._read, args=(self.process.stderr, False), daemon=True)]
            for thread in self._readers:
                thread.start()
            self.rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                   'clientInfo': {'name': 'teams-owned-work-browser', 'version': '1'}})
            self._write({'jsonrpc': '2.0', 'method': 'notifications/initialized', 'params': {}})
            tools = self.rpc('tools/list', {}).get('tools')
            if not isinstance(tools, list) or len(tools) > 128:
                raise WorkBrowserError('The installed browser connector inventory is invalid.')
            self.schemas = {item['name']: item['inputSchema'] for item in tools
                            if isinstance(item, dict) and isinstance(item.get('name'), str)
                            and isinstance(item.get('inputSchema'), dict)}
            if not REQUIRED <= self.schemas.keys() or any('pageId' not in self.schemas[name].get('properties', {})
                    for name in ('navigate_page', 'take_snapshot', 'click', 'fill', 'press_key', 'wait_for')):
                raise WorkBrowserError('The installed browser connector lacks explicit owned-page routing.')
            self._attaching = True
            try:
                self.tool('list_pages', {}, timeout=FIRST_ATTACHMENT_SECONDS)
                if self.last_proof.get('browser_version_responded') is not True:
                    raise WorkBrowserError('The owned CDP attachment was not verified.')
                self._attached = True
            finally:
                self._attaching = False
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def _read(self, pipe, protocol):
        total = 0
        try:
            while True:
                line = pipe.readline(MAX_WIRE + 1)
                if not line:
                    break
                total += len(line)
                if len(line) > MAX_WIRE or total > 8 * 1024 * 1024:
                    self._failed.set()
                    break
                if protocol:
                    value = json.loads(line.decode('utf-8', 'strict'))
                    if not isinstance(value, dict) or value.get('jsonrpc') != '2.0':
                        raise ValueError
                    # Notifications are not responses and never enter model context.
                    if 'id' in value:
                        if type(value['id']) is not int or not 1 <= value['id'] <= MAX_RPC:
                            raise ValueError
                        self._messages.put_nowait(value)
        except (OSError, UnicodeError, ValueError, queue.Full):
            self._failed.set()

    def _write(self, value):
        wire = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode() + b'\n'
        if len(wire) > 16 * 1024 or self.process is None or self.process.poll() is not None:
            raise WorkBrowserError('The owned browser connector is unavailable.')
        try:
            failed = threading.Event()
            def write():
                try:
                    remaining = memoryview(wire)
                    while remaining:
                        written = self.process.stdin.write(remaining)
                        if not written:
                            raise OSError
                        remaining = remaining[written:]
                    self.process.stdin.flush()
                except (OSError, ValueError):
                    failed.set()
            writer = threading.Thread(target=write, daemon=True)
            writer.start()
            writer.join(timeout=3)
            if writer.is_alive() or failed.is_set():
                self._failed.set()
                raise OSError
        except OSError:
            raise WorkBrowserError('The owned browser connector connection was lost.') from None

    def rpc(self, method, params, *, timeout=15):
        if self._serial >= MAX_RPC or self._failed.is_set():
            raise WorkBrowserError('The owned browser connector protocol limit was reached.')
        self._serial += 1
        identity = self._serial
        self._write({'jsonrpc': '2.0', 'id': identity, 'method': method, 'params': params})
        initial = self._attaching and method == 'tools/call' and params.get('name') == 'list_pages'
        if initial and self._consent is not None:
            self._consent.arm(process=self.process, parent_pid=os.getpid(), timeout=timeout)
        deadline = self.clock() + min(timeout, 50)
        succeeded = False
        try:
            while self.clock() < deadline:
                if self._failed.is_set() or self.process.poll() is not None:
                    raise WorkBrowserError('The owned browser connector connection was lost.')
                try:
                    value = self._messages.get(timeout=min(.1, max(.001, deadline - self.clock())))
                except queue.Empty:
                    continue
                if value['id'] < identity:
                    continue
                if value['id'] != identity or 'error' in value or not isinstance(value.get('result'), dict):
                    raise WorkBrowserError('The owned browser connector refused the bounded operation.')
                result = value['result']
                proof = (result.get('structuredContent') or {}).get('transport_proof')
                if isinstance(proof, dict):
                    allowed = {'version', 'browser_version_responded', 'owner_page_attachments', 'auto_attach_calls',
                        'runtime_or_network_calls', 'created_targets', 'owned_popup_count', 'unknown_target_effect',
                        'last_ax_node_count', 'last_ax_sha256', 'owned_targets_remaining'}
                    self.last_proof = {key: item for key, item in proof.items() if key in allowed
                        and (item is None or type(item) in (bool, int) or key == 'last_ax_sha256'
                             and isinstance(item, str) and re.fullmatch('[a-f0-9]{64}', item))}
                if result.get('isError') is True:
                    self.last_error_code = _error_code(result)
                    state = (result.get('structuredContent') or {}).get('effect_state')
                    error = WorkBrowserError(_error_message(result), code=self.last_error_code,
                        effect_state=state if state in ('none', 'confirmed', 'unknown') else 'unknown')
                    error.effect_proven = state in ('none', 'confirmed', 'unknown')
                    raise error
                succeeded = True
                return result
            raise WorkBrowserError('The owned browser operation timed out; its outcome is unconfirmed.')
        finally:
            if initial and self._consent is not None:
                self._consent.stop(attached=succeeded and self.last_proof.get('browser_version_responded') is True)

    def tool(self, name, arguments, *, timeout=15):
        if name not in REQUIRED:
            raise WorkBrowserError('This browser operation is not exposed.')
        return self.rpc('tools/call', {'name': name, 'arguments': arguments}, timeout=timeout)

    def aws_device_approval(self, arguments, *, timeout=40):
        """Private bound account renewal; absent from the model tool catalog."""
        result = self.rpc('aws_device_approval', arguments, timeout=min(timeout, 50))
        value = (result.get('structuredContent') or {}).get('aws_device')
        if (not isinstance(value, dict) or value.get('status') not in ('approved', 'unsupported', 'blocked')
                or value.get('reason') not in ('bound_device_approved', 'recognized_device_confirmation_unavailable', 'credentials_required')
                or type(value.get('cleanup_confirmed')) is not bool):
            raise WorkBrowserError('The issued AWS device confirmation was not verified.')
        return {key: value[key] for key in ('status', 'reason', 'cleanup_confirmed')}

    def __exit__(self, *_args):
        if self._attached and self.process is not None and self.process.poll() is None:
            try:
                self.cleanup_confirmed = self.rpc('shutdown', {}, timeout=10).get('cleanup_confirmed') is True
            except (ValueError, OSError):
                self.cleanup_confirmed = False
        if self._stack is not None:
            self._stack.close()
            self._stack = None
        if self._consent is not None:
            try:
                if not self._attached:
                    self._consent.cancel_failed_owned_prompt()
            finally:
                self._consent.close()
        if self.process is not None:
            for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
                if pipe is not None:
                    pipe.close()
        for thread in self._readers:
            thread.join(timeout=1)

    def evidence(self):
        return {**self.last_proof, 'driver_cleanup_confirmed': self.cleanup_confirmed, 'error_code': self.last_error_code,
                'native_consent': self._consent.evidence() if self._consent is not None else {'required': False}}
