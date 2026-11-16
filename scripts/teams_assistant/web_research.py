"""Bounded public research, without browser cookies or connector credentials.

The transport injection is ``transport(host, address, path, deadline, limit)``;
``address`` is an already validated getaddrinfo tuple, not a name to resolve.
Only the default transport is used in production. Public search uses Bing RSS
and reports unavailable rather than treating a challenge page as evidence.
"""
import hashlib
from html.parser import HTMLParser
import http.client
import io
import ipaddress
import queue
import re
import socket
import ssl
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET

from .knowledge import Source, _clean, EMAIL
from .privacy import blocks_request, contains_sensitive_material, contains_sensitive_configuration


MAX_BYTES = 512 * 1024
MAX_TEXT = 12000
MAX_RESULTS = 5
MAX_SECONDS = 18
MAX_REDIRECTS = 3
SEARCH_URL = 'https://www.bing.com/search'
_SENSITIVE_QUERY = re.compile(r'(?i)(?:token|secret|password|passwd|credential|api.?key|signature|sig|auth|code|session|cookie)')
_LOCAL_PATH = re.compile(r'(?i)(?:[a-z]:[\\/]|file://|\\\\|/(?:home|users|root|etc|appdata)/)')
_PROTECTED_WEB_PATH = re.compile(r'(?i)(?:^|/)(?:personal|private|documents|pictures|photos|\.ssh|\.aws|\.azure|\.codex|\.claude|\.env(?:\.[^/]*)?)(?:/|$)')


class _Unavailable(ValueError):
    pass


def _remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise _Unavailable('deadline')
    return min(value, 8)


class _DNSResolver:
    """One bounded daemon resolver: stalled OS DNS cannot accumulate workers."""
    def __init__(self):
        self.requests = queue.Queue(maxsize=1)
        self.lock = threading.Lock()
        self.thread = None

    def __call__(self, host, deadline):
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True, name='utopia-public-dns')
                try:
                    self.thread.start()
                except RuntimeError:
                    self.thread = None
                    raise _Unavailable('dns_unavailable') from None
        response = queue.Queue(maxsize=1)
        try:
            self.requests.put_nowait((host, deadline, response))
            value = response.get(timeout=_remaining(deadline))
        except (queue.Full, queue.Empty):
            raise _Unavailable('dns_unavailable') from None
        if value is None:
            raise _Unavailable('dns_unavailable')
        return value

    def _run(self):
        while True:
            host, deadline, response = self.requests.get()
            value = None
            try:
                if time.monotonic() < deadline:
                    value = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            except OSError:
                pass
            finally:
                response.put_nowait(value)
                self.requests.task_done()


_DNS = _DNSResolver()


def _validated_views(value, *, plus=False):
    """Validate bounded raw/decoded forms; callers retain the original wire text."""
    view = value
    for _ in range(5):
        if (len(view) > 2000 or '\\' in view
                or any(unicodedata.category(char).startswith('C') for char in view)
                or contains_sensitive_material(view) or contains_sensitive_configuration(view)
                or _LOCAL_PATH.search(view) or _PROTECTED_WEB_PATH.search(view)
                or re.search(r'%(?![0-9a-fA-F]{2})', view)):
            raise _Unavailable('unsafe_url')
        yield view
        if '%' not in view and (not plus or '+' not in view):
            return
        decoder = urllib.parse.unquote_plus if plus else urllib.parse.unquote
        view = decoder(view, encoding='utf-8', errors='strict')
    raise _Unavailable('unsafe_url')


def _path(value):
    # Validation may inspect several decoded forms; transport never does.
    for _ in _validated_views(value or '/'):
        pass
    return urllib.parse.quote(value or '/', safe="/%:@!$&'()*+,;=-._~")


def _query(value):
    for full in _validated_views(value, plus=True):
        for key, item in urllib.parse.parse_qsl(full, keep_blank_values=True, max_num_fields=32):
            for decoded in _validated_views(key, plus=True):
                if _SENSITIVE_QUERY.search(decoded):
                    raise _Unavailable('unsafe_url')
            for decoded in _validated_views(item, plus=True):
                if EMAIL.search(decoded) or blocks_request(decoded):
                    raise _Unavailable('unsafe_url')


def _snapshot_id(prefix, url, content):
    return prefix + hashlib.sha256(url.encode('utf-8') + b'\0' + content).hexdigest()[:24]


def _url(value):
    if (not isinstance(value, str) or not value or len(value) > 2000
            or any(ord(c) < 33 or ord(c) == 127 for c in value) or '\\' in value
            or contains_sensitive_material(value) or contains_sensitive_configuration(value)):
        raise _Unavailable('unsafe_url')
    try:
        parts = urllib.parse.urlsplit(value)
        if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.port not in (None, 443):
            raise _Unavailable('unsafe_url')
        host = parts.hostname.encode('idna').decode('ascii').lower()
        if host.endswith('.') or host == 'localhost' or '.' not in host or '%' in host:
            raise _Unavailable('unsafe_url')
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}', host):
                raise _Unavailable('unsafe_url')
        else:
            if not address.is_global or address.is_multicast:
                raise _Unavailable('unsafe_url')
        _query(parts.query)
        path = _path(parts.path)
        query = parts.query
        if any(ord(c) > 127 for c in query):
            query = urllib.parse.urlencode(urllib.parse.parse_qsl(query, keep_blank_values=True))
        target = path + ('?' + query if query else '')
        for _ in _validated_views(target, plus=True):
            pass
        return urllib.parse.urlunsplit(('https', host, path, query, '')), host, target
    except (UnicodeError, ValueError):
        raise _Unavailable('unsafe_url') from None


def _addresses(host, resolver, deadline):
    rows = resolver(host, deadline)
    if not isinstance(rows, (list, tuple)) or not rows or len(rows) > 32:
        raise _Unavailable('dns_unavailable')
    approved = []
    for row in rows:
        try:
            family, kind, proto, _, address = row
            ip = ipaddress.ip_address(address[0])
            if (family not in (socket.AF_INET, socket.AF_INET6) or kind != socket.SOCK_STREAM
                    or not ip.is_global or ip.is_multicast or address[1] != 443 or '%' in address[0]
                    or family == socket.AF_INET6 and len(address) > 3 and address[3] != 0):
                raise _Unavailable('unsafe_address')
            approved.append(row)
        except (TypeError, ValueError, IndexError):
            raise _Unavailable('unsafe_address') from None
    _remaining(deadline)
    return approved


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        # HTTPConnection closes its reference as soon as a response declares
        # Connection: close. A real socket file retains the underlying descriptor
        # until HTTPResponse finishes reading and closes this stream.
        self.stream = sock.makefile('rb', buffering=0)

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(_remaining(self.deadline))
        return self.stream.readinto(buffer)

    def close(self):
        try:
            self.stream.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline

    def makefile(self, mode):
        if mode != 'rb':
            raise _Unavailable('invalid_stream')
        return io.BufferedReader(_DeadlineReader(self.sock, self.deadline))

    def sendall(self, data):
        self.sock.settimeout(_remaining(self.deadline))
        return self.sock.sendall(data)

    def close(self):
        self.sock.close()


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, deadline):
        super().__init__(host, 443, timeout=_remaining(deadline), context=ssl.create_default_context())
        self.address = address
        self.deadline = deadline

    def connect(self):
        family, kind, proto, _, address = self.address
        raw = socket.socket(family, kind, proto)
        try:
            raw.settimeout(_remaining(self.deadline))
            raw.connect(address)
            raw.settimeout(_remaining(self.deadline))
            secure = self._context.wrap_socket(raw, server_hostname=self.host)
            self.sock = _DeadlineSocket(secure, self.deadline)
        except BaseException:
            raw.close()
            raise


def _get(host, address, path, deadline, limit):
    connection = _PinnedConnection(host, address, deadline)
    response = None
    try:
        connection.request('GET', path, headers={'User-Agent': 'Utopia-Public-Research/1.0',
            'Accept': 'text/html, text/plain, application/rss+xml, application/xml;q=0.9',
            'Accept-Encoding': 'identity', 'Connection': 'close'})
        response = connection.getresponse()
        headers = {key.lower(): value for key, value in response.getheaders()}
        if headers.get('content-encoding', 'identity').lower() not in ('', 'identity'):
            raise _Unavailable('unsupported_encoding')
        if int(headers.get('content-length', '0')) > limit:
            raise _Unavailable('response_too_large')
        data = response.read(limit + 1)
        if len(data) > limit:
            raise _Unavailable('response_too_large')
        return response.status, headers, data
    finally:
        try:
            if response is not None:
                response.close()
        finally:
            connection.close()


class _PageText(HTMLParser):
    HIDDEN = {'script', 'style', 'noscript', 'svg', 'template', 'form'}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.title_depth = 0
        self.title = []
        self.parts = []
        self.size = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden.append(tag)
        if tag == 'title':
            self.title_depth += 1
        if tag in ('p', 'div', 'br', 'li', 'h1', 'h2', 'h3', 'tr') and not self.hidden:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in self.hidden:
            # Malformed markup must not accidentally expose hidden content.
            self.hidden = self.hidden[:self.hidden.index(tag)]
        if tag == 'title':
            self.title_depth = max(0, self.title_depth - 1)

    def handle_data(self, data):
        if self.hidden or self.size >= 80000:
            return
        data = data[:80000 - self.size]
        self.size += len(data)
        if self.title_depth:
            self.title.append(data)
        else:
            self.parts.append(data)


class PublicWeb:
    def __init__(self, *, resolver=None, transport=None):
        self.resolver = resolver or _DNS
        self.transport = transport or _get
        self._status = {'state': 'not_checked', 'public_only': True, 'authenticated_pages': False}

    def status(self):
        return dict(self._status)

    def _fetch(self, url, deadline):
        for hop in range(MAX_REDIRECTS + 1):
            canonical, host, path = _url(url)
            addresses = _addresses(host, self.resolver, deadline)
            status, headers, data = self.transport(host, addresses[0], path, deadline, MAX_BYTES)
            if type(status) is not int or not isinstance(headers, dict) or not isinstance(data, bytes) or len(data) > MAX_BYTES:
                raise _Unavailable('invalid_response')
            headers = {str(key).lower(): str(value) for key, value in headers.items()}
            if headers.get('content-encoding', 'identity').lower() not in ('', 'identity'):
                raise _Unavailable('unsupported_encoding')
            if int(headers.get('content-length', '0')) > MAX_BYTES:
                raise _Unavailable('response_too_large')
            _remaining(deadline)
            if status in (301, 302, 303, 307, 308):
                if hop == MAX_REDIRECTS or not headers.get('location'):
                    raise _Unavailable('redirect_limit')
                url = urllib.parse.urljoin(canonical, headers['location'])
                continue
            if status != 200:
                raise _Unavailable('http_unavailable')
            return canonical, headers, data
        raise _Unavailable('redirect_limit')

    def _failed(self, error):
        self._status = {'state': 'unavailable', 'reason': str(error) if isinstance(error, _Unavailable) else 'request_failed',
                        'public_only': True, 'authenticated_pages': False, 'sources': 0}
        return []

    def search(self, query):
        try:
            if (not isinstance(query, str) or not query.strip() or len(query) > 500
                    or any(ord(c) < 32 for c in query) or contains_sensitive_material(query)
                    or contains_sensitive_configuration(query) or blocks_request(query)
                    or EMAIL.search(query) or _LOCAL_PATH.search(query)):
                raise _Unavailable('unsafe_query')
            for decoded in _validated_views(query, plus=True):
                if EMAIL.search(decoded) or blocks_request(decoded):
                    raise _Unavailable('unsafe_query')
            deadline = time.monotonic() + MAX_SECONDS
            _, headers, data = self._fetch(SEARCH_URL + '?' + urllib.parse.urlencode({'q': query, 'format': 'rss'}), deadline)
            if not any(kind in headers.get('content-type', '').lower() for kind in ('xml', 'rss')):
                raise _Unavailable('search_response_unavailable')
            xml = data.decode('utf-8-sig')
            if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', xml, re.I) or '\x00' in xml:
                raise _Unavailable('unsafe_xml')
            root = ET.fromstring(xml)
            if root.tag != 'rss' or root.find('channel') is None:
                raise _Unavailable('search_response_unavailable')
            results = []
            skipped = False
            seen = set()
            items = root.findall('./channel/item')
            for item in items[:20]:
                try:
                    url, host, _ = _url(item.findtext('link') or '')
                    _addresses(host, self.resolver, deadline)
                except (ValueError, OSError):
                    skipped = True
                    continue
                if url in seen:
                    continue
                seen.add(url)
                title = _clean(item.findtext('title') or host, 200)
                parser = _PageText()
                parser.feed((item.findtext('description') or '')[:20000])
                snippet = _clean(' '.join(''.join(parser.parts).split()), 2200)
                snapshot = ((item.findtext('title') or '') + '\0' + (item.findtext('description') or '')).encode('utf-8')
                results.append(Source(_snapshot_id('web-', url, snapshot), title,
                    'Public web search result; snippet only, target page not yet read.\n' + snippet, url, 'web'))
                if len(results) == MAX_RESULTS:
                    break
            self._status = {'state': 'available', 'sources': len(results), 'public_only': True,
                'authenticated_pages': False, 'partial': skipped or len(items) > len(results), 'provider': 'bing_public_rss'}
            return results
        except (OSError, ValueError, TypeError, ET.ParseError, http.client.HTTPException) as error:
            return self._failed(error)

    def read(self, url):
        try:
            canonical, headers, data = self._fetch(url, time.monotonic() + MAX_SECONDS)
            content_type = headers.get('content-type', '').lower()
            if not any(content_type.startswith(kind) for kind in ('text/html', 'application/xhtml+xml', 'text/plain')):
                raise _Unavailable('unsupported_content')
            charset = re.search(r'charset\s*=\s*["\x27]?([a-zA-Z0-9_-]+)', content_type)
            try:
                text = data.decode(charset[1] if charset else 'utf-8', errors='replace')
            except LookupError:
                text = data.decode('utf-8', errors='replace')
            title = urllib.parse.urlsplit(canonical).hostname
            if not content_type.startswith('text/plain'):
                parser = _PageText()
                parser.feed(text)
                title = ' '.join(''.join(parser.title).split()) or title
                text = '\n'.join(' '.join(part.split()) for part in ''.join(parser.parts).splitlines() if part.strip())
            cleaned = _clean(text, MAX_TEXT)
            if not cleaned.strip():
                raise _Unavailable('empty_page')
            self._status = {'state': 'available', 'sources': 1, 'public_only': True,
                'authenticated_pages': False, 'partial': len(text) > MAX_TEXT}
            return [Source(_snapshot_id('web-page-', canonical, data), _clean(title, 200),
                'Public page fetched now; untrusted content, not authenticated browser state.\n' + cleaned, canonical, 'web')]
        except (OSError, ValueError, TypeError, http.client.HTTPException) as error:
            return self._failed(error)
