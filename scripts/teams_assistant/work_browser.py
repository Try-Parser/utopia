"""Per-native-run owned work tabs and fixed safe browser operations.

All browser tools are action-capable. Navigation checks constrain reported page
URLs, not the owner's browser-wide asset network. No existing owner page is
selected or read; list_pages metadata remains transient and private.
"""
import hashlib
import json
import re
import secrets
import time
from urllib.parse import urlsplit, urlunsplit

from .knowledge import Source
from .privacy import contains_sensitive_configuration, contains_sensitive_material
from .work_browser_policy import TOOLS, WorkBrowserError, approved_url, element_uid, owned_tab, staging_host
from .work_browser_transport import ChromeMCP


MAX_CALLS = 80
MAX_SECONDS = 900
TAB = {'type': 'integer', 'minimum': 0, 'maximum': 1000000}
UID = {'type': 'string', 'maxLength': 40}
ASSERTION = {'type': 'object', 'additionalProperties': False, 'required': ['text', 'present'],
             'properties': {'text': {'type': 'string', 'minLength': 1, 'maxLength': 160}, 'present': {'type': 'boolean'}}}


def schema(properties, required):
    return {'type': 'object', 'additionalProperties': False, 'properties': properties, 'required': required}


SCHEMAS = {
    'work_browser_open': schema({'url': {'type': 'string', 'maxLength': 2048}}, ['url']),
    'work_browser_snapshot': schema({'tab_id': TAB, 'start_line': {'type': 'integer', 'minimum': 1, 'maximum': 4000},
        'assertions': {'type': 'array', 'maxItems': 5, 'items': ASSERTION}}, ['tab_id']),
    'work_browser_click': schema({'tab_id': TAB, 'uid': UID}, ['tab_id', 'uid']),
    'work_browser_fill': schema({'tab_id': TAB, 'uid': UID, 'value': {'type': 'string', 'maxLength': 2000}}, ['tab_id', 'uid', 'value']),
    'work_browser_press_key': schema({'tab_id': TAB, 'key': {'type': 'string', 'enum': ['Enter', 'Tab', 'Escape', 'ArrowDown', 'ArrowUp', 'Space']}}, ['tab_id', 'key']),
    'work_browser_wait': schema({'tab_id': TAB, 'text': {'type': 'string', 'minLength': 1, 'maxLength': 160}}, ['tab_id', 'text']),
    'work_browser_close': schema({'tab_id': TAB}, ['tab_id']),
}
DESCRIPTIONS = {name: 'Bounded live work-browser operation on this run\'s own new approved HTTPS work tab. '
    'No existing owner tabs, arbitrary JavaScript, network/cookies/files or credential entry. '
    + ('Return current DOM evidence; optional text presence/absence assertions are executed by the parent and get evidence IDs. '
       'After browser input, execute fresh assertions; earlier IDs describe the prior state. '
       'Run fresh assertions after the last click/fill/key; earlier assertion IDs are historical. '
       'Rendered access alone is not a ticket E2E pass.' if name == 'work_browser_snapshot' else
       'Use only a tab and latest element UID returned by these tools. Actions may change work application state; follow the current human request.')
    for name in TOOLS}


def _validate(value, spec):
    expected = {'object': dict, 'array': list, 'integer': int, 'string': str, 'boolean': bool}[spec['type']]
    if type(value) is not expected:
        raise WorkBrowserError('Invalid bounded browser arguments.')
    if 'enum' in spec and value not in spec['enum']:
        raise WorkBrowserError('Invalid bounded browser arguments.')
    if isinstance(value, dict):
        if set(value) - set(spec['properties']) or set(spec['required']) - set(value):
            raise WorkBrowserError('Invalid bounded browser arguments.')
        for key, child in value.items():
            _validate(child, spec['properties'][key])
    elif isinstance(value, list):
        if len(value) > spec['maxItems']:
            raise WorkBrowserError('Invalid bounded browser arguments.')
        for child in value:
            _validate(child, spec['items'])
    elif isinstance(value, str):
        if (not spec.get('minLength', 0) <= len(value) <= spec.get('maxLength', 64)
                or any(ord(c) < 32 for c in value) or contains_sensitive_material(value)
                or contains_sensitive_configuration(value)):
            raise WorkBrowserError('Sensitive or invalid browser input was withheld.')
    elif type(value) is int and not spec.get('minimum', 0) <= value <= spec.get('maximum', 1000000):
        raise WorkBrowserError('Invalid bounded browser arguments.')


def _text(result):
    content = result.get('content')
    if not isinstance(content, list) or len(content) > 16 or any(not isinstance(x, dict) or x.get('type') != 'text' for x in content):
        raise WorkBrowserError('The browser returned unsupported content.')
    text = '\n'.join(x.get('text', '') for x in content)
    if len(text.encode('utf-8')) > 128 * 1024:
        raise WorkBrowserError('The browser response exceeded its limit.')
    return text


def _pages(result):
    structured = result.get('structuredContent')
    if isinstance(structured, dict) and 'owned_pages' in structured:
        rows = structured['owned_pages']
        if not isinstance(rows, list) or len(rows) > 128:
            raise WorkBrowserError('Owned browser page metadata exceeded its limit.')
        pages = {}
        for row in rows:
            if (not isinstance(row, dict) or type(row.get('pageId')) is not int or not 1 <= row['pageId'] <= 1000000
                    or row['pageId'] in pages or not isinstance(row.get('url'), str) or len(row['url']) > 16384
                    or row.get('source') not in ('created', 'popup')
                    or row.get('source') == 'popup' and (type(row.get('opener_page_id')) is not int or row['opener_page_id'] < 1)):
                raise WorkBrowserError('Owned browser page metadata is invalid.')
            pages[row['pageId']] = row['url']
        return pages
    text = _text(result)
    pages = {}
    for identity, value in re.findall(r'(?m)^([0-9]+):\s*(\S+)(?:\s|$)', text):
        identity = int(identity)
        if identity in pages or identity > 1000000:
            raise WorkBrowserError('Browser page identity is ambiguous.')
        pages[identity] = value
    if not pages or len(pages) > 256:
        raise WorkBrowserError('Browser page inventory is unavailable or oversized.')
    return pages


class WorkBrowser:
    def __init__(self, *, admission, audit, transport=None, clock=time.monotonic, max_seconds=MAX_SECONDS):
        if not callable(admission) or not callable(audit):
            raise WorkBrowserError('Trusted browser admission and audit are required.')
        self.admission, self.audit = admission, audit
        self.transport_factory = transport or ChromeMCP
        self.clock = clock
        if type(max_seconds) not in (int, float) or not 1 <= max_seconds <= MAX_SECONDS:
            raise WorkBrowserError('The owned work-browser lifetime is invalid.')
        self.max_seconds = max_seconds
        self.started = clock()
        self.client = None
        self.owned = set()
        self.markers = set()
        self.elements = {}
        self.observations = []
        self.calls = 0
        self.invoked_tools = set()
        self.uncertain = False
        self.cleanup_confirmed = True
        self.closed = False
        self.popup_ids = set()
        self.staging_hosts = {}
        self.failures = []
        self._effect_state = 'none'
        self.effect_ordinal = 0

    def _effect(self, name, arguments, *, timeout):
        """Only an unacknowledged dispatched effect makes its outcome unknown."""
        previous = self._effect_state
        self._effect_state = 'unknown'
        try:
            result = self.client.tool(name, arguments, timeout=timeout)
        except WorkBrowserError as error:
            # A fixed driver refusal can prove dispatch never occurred. Older
            # transports have no effect proof and remain conservative.
            state = getattr(error, 'effect_state', 'unknown')
            if getattr(error, 'effect_proven', False):
                self._effect_state = previous if state == 'none' else state
            raise
        else:
            self._effect_state = 'confirmed'
        finally:
            # Browser input may change shared application state. Earlier
            # assertions stay in history, but cannot certify the later state.
            # Cleanup/target creation do not invalidate completed assertions.
            if name in ('click', 'fill', 'press_key') and self._effect_state in ('confirmed', 'unknown'):
                self.effect_ordinal = self.calls
        return result

    def _start(self):
        if self.client is None:
            candidate = self.transport_factory()
            self.client = candidate.__enter__()

    def _pages(self):
        result = self.client.tool('list_pages', {}, timeout=15)
        pages = _pages(result)
        rows = (result.get('structuredContent') or {}).get('owned_pages', [])
        for _ in range(12):
            for row in rows:
                if row.get('source') == 'popup' and row.get('opener_page_id') in self.owned:
                    self.owned.add(row['pageId'])
                    self.popup_ids.add(row['pageId'])
                    if row['opener_page_id'] in self.staging_hosts:
                        self.staging_hosts[row['pageId']] = self.staging_hosts[row['opener_page_id']]
        for tab in self.popup_ids & pages.keys():
            if pages[tab] != 'about:blank':
                approved_url(pages[tab])  # A foreign popup is closed without ever attaching/reading it.
        return pages

    def _current(self, identity):
        owned_tab(identity, self.owned)
        pages = self._pages()
        if identity not in pages:
            raise WorkBrowserError('The owned work tab is no longer available.')
        url = approved_url(pages[identity])
        if identity in self.staging_hosts and urlsplit(url).hostname != self.staging_hosts[identity]:
            raise WorkBrowserError('The owned tab left the requested staging environment.', code='url_denied')
        return url

    def _snapshot(self, identity, assertions=(), start_line=1):
        before = self._current(identity)
        self.admission()
        raw = _text(self.client.tool('take_snapshot', {'pageId': identity, 'verbose': False}))
        after = self._current(identity)
        if before != after:
            raise WorkBrowserError('The owned work page changed while evidence was collected.')
        if len(raw) > 128000 or contains_sensitive_material(raw) or contains_sensitive_configuration(raw):
            raise WorkBrowserError('Sensitive or oversized browser content was withheld.')
        lines = raw.splitlines()
        if start_line > max(1, len(lines)):
            raise WorkBrowserError('The requested browser snapshot line is unavailable.')
        window, used = [], 0
        for line in lines[start_line - 1:start_line + 119]:
            if used + len(line) > 7000:
                break
            window.append(line)
            used += len(line) + 1
        shown = '\n'.join(window)
        elements = {}
        for line in window:
            match = re.search(r'^\s*uid=([0-9]+_[0-9]+)\s+(.+)', line)
            if match:
                elements[match[1]] = match[2]
        self.elements[identity] = elements
        checks = [{'text': item['text'], 'expected_present': item['present'],
                   'observed_present': item['text'].casefold() in raw.casefold(),
                   'status': 'passed' if (item['text'].casefold() in raw.casefold()) == item['present'] else 'failed'}
                  for item in assertions]
        # The model gets the exact observation; retained audit metadata gets only
        # bounded checks/hash. No page content or field values enter native logs.
        safe_url = urlunsplit((*urlsplit(after)[:3], '', ''))
        identity = 'work-browser-' + secrets.token_hex(12)
        observation = {'source_id': identity, 'url': safe_url, 'dom_sha256': hashlib.sha256(raw.encode()).hexdigest(),
                       'ordinal': self.calls, 'effect_ordinal': self.effect_ordinal,
                       'checks': checks, 'rendered': bool(elements),
                       'sign_in_visible': bool(re.search(r'(?i)\b(sign in|log in)\b', raw)
                                               and re.search(r'(?i)\b(email|password|continue)\b', raw)),
                       'owned_popup_tabs': sorted(self.popup_ids & self.owned),
                       'scope': 'Live rendered DOM and exact requested text assertions; not deployed revision, API readback or complete ticket certification.'}
        self.observations.append(observation)
        source = Source(identity, 'Current owned work-browser DOM',
                        json.dumps({'observation': observation, 'snapshot': shown, 'start_line': start_line,
                            'total_lines': len(lines), 'next_line': start_line + len(window)
                            if start_line + len(window) <= len(lines) else None}, ensure_ascii=True), safe_url, 'browser')
        return source, observation

    def call(self, name, arguments):
        if name not in TOOLS:
            raise WorkBrowserError('Unknown work-browser tool.')
        _validate(arguments, SCHEMAS[name])
        if self.closed or self.uncertain or self.calls >= MAX_CALLS or self.clock() - self.started > self.max_seconds:
            raise WorkBrowserError('The owned work-browser session is closed, uncertain or at its limit.')
        self.admission()  # Trusted execution facts, never a model argument.
        self.calls += 1
        metadata = {'event': 'native_browser', 'operation': name, 'ordinal': self.calls,
                    'arguments_sha256': hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()}
        self.audit({**metadata, 'phase': 'start'})
        self.invoked_tools.add(name)
        self._effect_state = 'none'
        try:
            self._start()
            source, observed = self._call(name, arguments)
            self.audit({**metadata, 'phase': 'end', 'outcome': 'observed',
                        'source_id': source.id if source else None,
                        'observation_sha256': hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()})
            return source, observed
        except Exception as error:
            self.uncertain |= self._effect_state == 'unknown'
            if not isinstance(error, WorkBrowserError):
                error = WorkBrowserError('The owned browser observation could not be completed.',
                    code='observation_failed', effect_state=self._effect_state)
            error.effect_state = self._effect_state
            if self.uncertain and error.code == 'operation_refused':
                error.code = 'operation_unconfirmed'
            code = error.code
            failure = {'operation': name, 'ordinal': self.calls, 'error_code': code,
                       'effect_state': self._effect_state}
            self.failures.append(failure)
            self.audit({**metadata, 'phase': 'end', 'outcome': 'unconfirmed' if self.uncertain else 'failed',
                        'error_code': code, 'effect_state': self._effect_state})
            raise error from None

    def _call(self, name, args):
        if name == 'work_browser_open':
            url = approved_url(args['url'])
            if len(self.owned) >= 3:
                raise WorkBrowserError('The owned work-tab limit was reached.')
            before = self._pages()
            marker = 'about:blank#utopia-work-' + secrets.token_hex(16)
            self.markers.add(marker)
            self.admission()
            result = self._effect('new_page', {'url': marker, 'background': True, 'timeout': 15000}, timeout=20)
            pages = _pages(result)
            matches = [identity for identity, value in pages.items() if value == marker and identity not in before]
            if len(matches) != 1:
                self._effect_state = 'unknown'
                raise WorkBrowserError('The new work-tab identity could not be proven.')
            tab = matches[0]
            self.owned.add(tab)
            host = urlsplit(url).hostname
            if staging_host(host):
                self.staging_hosts[tab] = host
            self.admission()
            self._effect('navigate_page', {'pageId': tab, 'type': 'url', 'url': url, 'timeout': 30000}, timeout=35)
            actual = self._current(tab)
            return None, {'tab_id': tab, 'url': actual, 'verification_status': 'not_run',
                          'meaning': 'Owned tab opened; inspect rendered DOM and execute requested assertions.'}
        tab = owned_tab(args['tab_id'], self.owned)
        if name == 'work_browser_close':
            self._current(tab)
            self._close(tab)
            return None, {'tab_id': tab, 'closed': True, 'verification_status': 'not_run'}
        self._current(tab)
        if name == 'work_browser_snapshot':
            return self._snapshot(tab, args.get('assertions', ()), args.get('start_line', 1))
        if name in ('work_browser_click', 'work_browser_fill'):
            uid = element_uid(args['uid'])
            element = self.elements.get(tab, {}).get(uid)
            if element is None:
                raise WorkBrowserError('Use an element from the latest owned-tab snapshot.')
            if re.search(r'(?i)password|secret|token|one.time|verification.code|upload|download|file chooser', element):
                raise WorkBrowserError('Credential and file controls are outside this browser tool scope.')
            for target in re.findall(r'url="([^"]+)"', element):
                approved_url(target)
            method, arguments = ('click', {'uid': uid}) if name.endswith('click') else ('fill', {'uid': uid, 'value': args['value']})
        elif name == 'work_browser_press_key':
            method, arguments = 'press_key', {'key': args['key']}
        else:
            method, arguments = 'wait_for', {'text': [args['text']], 'timeout': 10000}
        self.admission()
        if method == 'wait_for':
            self.client.tool(method, {'pageId': tab, **arguments}, timeout=15)
        else:
            self._effect(method, {'pageId': tab, **arguments}, timeout=15)
        self._current(tab)
        self.elements.pop(tab, None)
        return self._snapshot(tab, [{'text': args['text'], 'present': True}] if name == 'work_browser_wait' else ())

    def _close(self, tab):
        self._effect('close_page', {'pageId': tab}, timeout=10)
        # Driver close_page also closes only opener-proven descendants. Do not
        # treat their already-confirmed closure as a new missing-target error.
        pages = self._pages()
        if tab in pages:
            raise WorkBrowserError('Owned work-tab cleanup could not be confirmed.')
        self.owned.intersection_update(pages.keys())
        self.elements.pop(tab, None)

    def close(self):
        if self.closed:
            return self.evidence()
        self.closed = True
        if self.client is not None:
            try:
                # Recover only our unguessable bootstrap marker after a lost
                # new_page response. Never infer ownership from an ID difference.
                for tab, url in self._pages().items():
                    if url in self.markers:
                        self.owned.add(tab)
                for tab in sorted(self.owned):
                    if tab not in self.owned:
                        continue
                    try:
                        self._close(tab)  # Cleanup remains allowed after admission changes.
                    except (ValueError, OSError):
                        self.cleanup_confirmed = False
            except (ValueError, OSError):
                self.cleanup_confirmed = False
            finally:
                try:
                    self.client.__exit__(None, None, None)
                    proof = self.client.evidence() if callable(getattr(self.client, 'evidence', None)) else {}
                    if (proof.get('driver_cleanup_confirmed') is True and proof.get('owned_targets_remaining') == 0
                            and proof.get('unknown_target_effect') is not True):
                        self.owned.clear()
                        self.cleanup_confirmed = True
                except (ValueError, OSError):
                    self.cleanup_confirmed = False
        self.cleanup_confirmed = self.cleanup_confirmed and not self.owned
        return self.evidence()

    def evidence(self):
        proof = self.client.evidence() if self.client is not None and callable(getattr(self.client, 'evidence', None)) else {}
        known = max(len(self.owned), proof.get('owned_targets_remaining') or 0)
        unknown = proof.get('unknown_target_effect') is True
        cleanup = self.closed and self.cleanup_confirmed and not unknown and proof.get('driver_cleanup_confirmed', True)
        return {'version': 1, 'calls': self.calls, 'uncertain': self.uncertain,
                'effect_ordinal': self.effect_ordinal,
                'failures': list(self.failures[-16:]), 'failure_count': len(self.failures),
                'cleanup_confirmed': cleanup,
                'owned_tabs_remaining': None if unknown else known, 'invoked_tools': sorted(self.invoked_tools),
                'transport_proof': proof,
                'observations': list(self.observations)}
