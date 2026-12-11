"""Bounded Microsoft Graph access and private workstation OAuth.

An injectable transport is a callable ``(method, url, *, headers, body, timeout)``
returning ``(status, response_headers, response_bytes)``. It MUST NOT follow
redirects. The default implementation enforces that rule. Callers validate URLs
before passing bearer credentials, and never include upstream bodies in errors.
No login, browser, Graph call or token persistence occurs during import.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import weakref
from .win32_types import DataBlob, DATA_BLOB_POINTER
import threading
import time
import urllib.parse
import uuid
import webbrowser
from .formatting import teams_html
from .graph_http import MAX_RESPONSE, _NoRedirect, read_response
from .owned_process import owned_process


GRAPH = "https://graph.microsoft.com/v1.0"
CHANNEL_WINDOW_SECONDS = 30
BASE_SCOPES = ("openid", "profile", "offline_access", "User.Read", "Chat.Read", "ChatMessage.Send")
CHANNEL_SCOPES = {"ChannelMessage.Read.All", "ChannelMessage.Send", "Team.ReadBasic.All", "Channel.ReadBasic.All", "ChannelMember.Read.All"}
FILE_SCOPES = {"Files.Read.All"}  # Optional attached-file reading: its own vault, never in BASE_SCOPES.


class ApiError(Exception):
    """Redacted failure; uncertain means a write may already have succeeded."""

    def __init__(self, message, status=None, retry_after=None, uncertain=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.uncertain = uncertain


class RequestDeadline(ApiError):
    """A bounded read may resume its unchanged page on the next worker pass."""


def _remaining_timeout(deadline, maximum=30):
    if deadline is None:return maximum
    remaining=deadline-time.monotonic()
    if remaining<=0:raise RequestDeadline('Microsoft read budget is exhausted')
    return min(maximum,remaining)


def default_transport(method, url, *, headers, body, timeout):
    """Return bounded bytes, including HTTP error responses, without redirects."""
    status, received, raw = read_response(method, url, headers=headers, body=body, timeout=timeout)
    if len(raw) > MAX_RESPONSE:
        raise ApiError("Microsoft response exceeded the configured size limit", uncertain=method == "POST")
    return status, received, raw


def deadline_transport(method, url, headers, body, deadline, keep=(), limit=None):
    # Socket timeouts measure idle time. An owned process also lets the parent
    # cancel resolution, TLS, response headers or a body that never goes idle.
    helper = Path(__file__).with_name('graph_http.py').resolve()
    executable = Path(sys.executable)
    if os.name == 'nt' and executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    command = [str(executable), '-I', '-S', '-B', str(helper)]
    envelope = json.dumps([method, url, headers, body is not None, deadline, list(keep), limit]).encode()  # keep: extra headers
    wire = envelope + b'\n' + (body or b'')
    env = os.environ.copy()
    env.pop('SSLKEYLOGFILE', None)
    # On Windows communicate(input) can block writing to a pipe before its
    # timeout starts. Kill/reap first, then join the pipe exchange and close it.
    with (ExitStack() as pipes, ThreadPoolExecutor(max_workers=1) as exchange,
          owned_process(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, env=env) as child):
        pipes.enter_context(child.stdin)
        pipes.enter_context(child.stdout)
        result = exchange.submit(child.communicate, wire)
        try:
            output, _ = result.result(timeout=_remaining_timeout(deadline))
        except TimeoutError:
            raise RequestDeadline('Microsoft read budget is exhausted') from None
        _remaining_timeout(deadline)
        if child.returncode:
            raise OSError('Microsoft HTTP transport failed')
    metadata, raw = output.split(b'\n', 1)
    status, received = json.loads(metadata)
    return status, received, raw


def _retry_after(headers):
    value = next((str(v) for k, v in headers.items() if k.lower() == "retry-after"), "")
    try:
        return min(86400, max(0, int(value)))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return min(86400, max(0, int((date - datetime.now(timezone.utc)).total_seconds())))
        except (ValueError, TypeError, OverflowError):
            return None


def _json_call(transport, method, url, *, headers=None, body=None, write=False, deadline=None):
    timeout=_remaining_timeout(deadline)
    try:
        if deadline is not None and transport is default_transport:
            status, response_headers, raw = deadline_transport(method, url, headers or {}, body, deadline)
        else:
            status, response_headers, raw = transport(method, url, headers=headers or {}, body=body, timeout=timeout)
    except RequestDeadline:
        if write:
            raise RequestDeadline("Microsoft write outcome is unknown", uncertain=True) from None
        raise
    except ApiError as error:
        # An injected transport must not be able to leak arbitrary exception text.
        raise ApiError("Microsoft request failed", status=error.status,
                       retry_after=error.retry_after, uncertain=write or error.uncertain) from None
    except Exception:
        if not write:
            _remaining_timeout(deadline)
        raise ApiError("Microsoft request did not complete", uncertain=write) from None
    if not isinstance(status, int) or not isinstance(response_headers, dict) or not isinstance(raw, bytes):
        raise ApiError("Microsoft returned an invalid transport response", uncertain=write)
    if not 200 <= status < 300:
        raise ApiError("Microsoft rejected the request", status=status,
                       retry_after=_retry_after(response_headers),
                       uncertain=write and (status >= 500 or status in (408,)))
    if len(raw) > MAX_RESPONSE:
        raise ApiError("Microsoft response exceeded the configured size limit", uncertain=write)
    if not raw:
        return {}
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ApiError("Microsoft returned invalid JSON", uncertain=write) from None
    if not isinstance(result, dict):
        raise ApiError("Microsoft returned an invalid response shape", uncertain=write)
    return result


class _DPAPI:
    """Current Windows user encryption; deliberately no plaintext fallback."""

    @staticmethod
    def _convert(data, decrypt=False):
        if os.name != "nt":
            raise ApiError("Windows DPAPI is required for the token vault")

        buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        source = DataBlob(len(data), buffer)
        target = DataBlob()
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        if decrypt:
            operation = crypt.CryptUnprotectData
            operation.argtypes = [DATA_BLOB_POINTER, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, DATA_BLOB_POINTER]
            arguments = [ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)]
        else:
            operation = crypt.CryptProtectData
            operation.argtypes = [DATA_BLOB_POINTER, wintypes.LPCWSTR, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, DATA_BLOB_POINTER]
            arguments = [ctypes.byref(source), "Local Teams assistant", None, None, None, 1, ctypes.byref(target)]
        operation.restype = wintypes.BOOL
        if not operation(*arguments):
            raise ApiError("Windows could not access the private token vault")
        try:
            return ctypes.string_at(target.data, target.size)
        finally:
            kernel.LocalFree(target.data)

    def protect(self, data):
        return self._convert(data)

    def unprotect(self, data):
        return self._convert(data, decrypt=True)


class TokenVault:
    """DPAPI-protected JSON; adapter injection is for offline tests only."""

    def __init__(self, path, adapter=None):
        self.path = Path(path)
        self.adapter = adapter or _DPAPI()

    def load(self):
        try:
            if not self.path.exists():
                return {}
            if self.path.is_symlink() or self.path.stat().st_size > MAX_RESPONSE:
                raise ValueError("invalid vault")
            value = json.loads(self.adapter.unprotect(self.path.read_bytes()))
            if not isinstance(value, dict):
                raise ValueError("invalid vault")
            return value
        except Exception:
            raise ApiError("Unable to read the private token vault; sign in again") from None

    def save(self, value):
        temporary = None
        try:
            if not isinstance(value, dict) or self.path.is_symlink():
                raise ValueError("invalid vault")
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            protected = self.adapter.protect(json.dumps(value, separators=(",", ":")).encode("utf-8"))
            temporary = self.path.with_name(self.path.name + "." + secrets.token_hex(8) + ".tmp")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(protected)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        except Exception:
            raise ApiError("Unable to save the private token vault") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass  # Any leftover temporary file is already DPAPI-encrypted.


_THREAD_LOCKS = weakref.WeakValueDictionary()
_THREAD_LOCKS_GUARD = threading.Lock()


@contextmanager
def _vault_lock(path, timeout=35, deadline=None):
    """Serialize token refresh in this process and across local processes."""
    key = str(Path(path).absolute())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
    if not lock.acquire(timeout=_remaining_timeout(deadline,timeout)):
        _remaining_timeout(deadline)
        raise ApiError("Another sign-in operation is still running")
    stream = None
    acquired = False
    try:
        lock_path = Path(key + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if lock_path.is_symlink():
            raise ApiError("Invalid private token lock")
        stream = open(lock_path, "a+b")
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        lock_deadline = min(time.monotonic()+timeout, deadline) if deadline is not None else time.monotonic()+timeout
        while not acquired:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                _remaining_timeout(deadline)
                if time.monotonic() >= lock_deadline:
                    raise ApiError("Another sign-in operation is still running") from None
                time.sleep(max(0,min(0.05,lock_deadline-time.monotonic())))
        yield
    except OSError:
        raise ApiError("Unable to lock the private sign-in store") from None
    finally:
        try:
            if stream:
                try:
                    if acquired:
                        stream.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(stream, fcntl.LOCK_UN)
                except OSError:
                    pass  # Closing the descriptor also releases the OS lock.
                finally:
                    stream.close()
        finally:
            lock.release()


def _uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise ApiError("A valid client and tenant identifier are required") from None


class OAuthClient:
    """Tenant-pinned desktop PKCE flow; unattended refresh never opens a browser."""

    def __init__(self, config, vault, transport=None):
        self.client_id = _uuid(config.get("client_id"))
        self.tenant_id = _uuid(config.get("tenant_id"))
        extra = config.get("graph_scopes", [])
        if not isinstance(extra, (list, tuple)) or any(item not in CHANNEL_SCOPES | FILE_SCOPES for item in extra):
            raise ApiError("Unsupported additional Microsoft Graph scope")
        self.scopes = tuple(dict.fromkeys((*BASE_SCOPES, *extra)))
        self.authority = "https://login.microsoftonline.com/" + self.tenant_id + "/oauth2/v2.0"
        self.vault = vault
        self.transport = transport or default_transport

    def _load(self):
        value = self.vault.load()
        if value and (value.get("tenant_id") != self.tenant_id or value.get("client_id") != self.client_id):
            raise ApiError("The saved sign-in belongs to a different application or tenant")
        return value

    def _exchange(self, values, deadline=None):
        values.update(client_id=self.client_id, scope=" ".join(self.scopes))
        return _json_call(self.transport, "POST", self.authority + "/token",
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          body=urllib.parse.urlencode(values).encode("ascii"), deadline=deadline)

    def _save_tokens(self, response, previous=None, nonce=None):
        access = response.get("access_token")
        if not isinstance(access, str) or not access or len(access) > 64000:
            raise ApiError("Sign-in returned an invalid access token")
        previous = previous or {}
        identity = previous.get("identity_id")
        if nonce is not None:
            # Claims are received directly from our TLS-pinned token endpoint, not
            # accepted from an untrusted caller as a bearer authentication proof.
            try:
                encoded = response["id_token"].split(".")[1]
                claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
                issuer = "https://login.microsoftonline.com/" + self.tenant_id + "/v2.0"
                if (claims.get("tid") != self.tenant_id or claims.get("aud") != self.client_id
                        or claims.get("iss") != issuer or claims.get("exp", 0) <= time.time()
                        or not secrets.compare_digest(str(claims.get("nonce", "")), nonce)):
                    raise ValueError("invalid claims")
                identity = _uuid(claims["oid"])
            except Exception:
                raise ApiError("Sign-in identity or tenant validation failed") from None
        try:
            expires = int(response.get("expires_in", 0))
        except (TypeError, ValueError):
            raise ApiError("Sign-in returned an invalid token lifetime") from None
        if not 60 <= expires <= 172800:
            raise ApiError("Sign-in returned an invalid token lifetime")
        refresh = response.get("refresh_token", previous.get("refresh_token"))
        if not isinstance(refresh, str) or not refresh or len(refresh) > 64000:
            raise ApiError("Sign-in did not provide a usable refresh token")
        value = {"client_id": self.client_id, "tenant_id": self.tenant_id,
                 "access_token": access, "refresh_token": refresh,
                 "expires_at": time.time() + expires, "identity_id": identity,
                 "scopes": response.get("scope", " ".join(self.scopes))}
        self.vault.save(value)
        return value

    def login(self, open_browser=True):
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        callback = {}

        class LoopbackServer(HTTPServer):
            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(3)
                return connection, address

            def handle_error(self, request, client_address):
                # Never emit callback request diagnostics or authorization codes.
                pass

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # Authorization codes and callback URLs must not be logged.

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != "/" or len(self.path) > 16384:
                    self.send_error(404)
                    return
                try:
                    values = urllib.parse.parse_qs(parsed.query, max_num_fields=16)
                except ValueError:
                    self.send_error(400)
                    return
                valid = (len(values.get("state", [])) == 1
                         and secrets.compare_digest(values["state"][0].encode("utf-8"), state.encode("ascii")))
                if not valid:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Sign-in state mismatch. Close this tab and retry sign-in.")
                    callback["error"] = True
                    return
                code = values.get("code", [])
                if len(code) == 1 and 0 < len(code[0]) <= 8192 and "error" not in values:
                    callback["code"] = code[0]
                else:
                    callback["error"] = True
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b"Sign-in received. You can close this tab and return to the terminal.")

        with _vault_lock(self.vault.path):
            with LoopbackServer(("127.0.0.1", 0), Handler) as server:
                server.timeout = 1
                redirect = "http://localhost:" + str(server.server_port)
                query = urllib.parse.urlencode({"client_id": self.client_id, "response_type": "code",
                        "redirect_uri": redirect, "response_mode": "query", "scope": " ".join(self.scopes),
                        "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"})
                authorize_url = self.authority + "/authorize?" + query
                if not open_browser or not webbrowser.open(authorize_url):
                    raise ApiError("Unable to open the sign-in browser; interactive browser login is required")
                deadline = time.monotonic() + 180
                while not callback and time.monotonic() < deadline:
                    server.handle_request()
                if callback.get("error") or not callback.get("code"):
                    raise ApiError("Sign-in was cancelled, expired, or failed state validation")
                response = self._exchange({"grant_type": "authorization_code", "code": callback["code"],
                                           "redirect_uri": redirect, "code_verifier": verifier})
                self._save_tokens(response, nonce=nonce)
        return self.status()

    def access_token(self, expected_identity=None, deadline=None):
        with _vault_lock(self.vault.path,deadline=deadline):
            value = self._load()
            if not value:
                raise ApiError("Sign-in is required; run login first", status=401)
            if expected_identity is not None and value.get('identity_id')!=expected_identity:
                raise ApiError('The saved sign-in account changed; reconnect the intended account',status=401)
            try:
                fresh = float(value.get("expires_at", 0)) > time.time() + 90
            except (ValueError, TypeError):
                fresh = False
            if fresh and isinstance(value.get("access_token"), str):
                return value["access_token"]
            refresh = value.get("refresh_token")
            if not isinstance(refresh, str) or not refresh:
                raise ApiError("Sign-in has expired; run login again", status=401)
            values={"grant_type": "refresh_token", "refresh_token": refresh}
            response = self._exchange(values,deadline=deadline) if deadline is not None else self._exchange(values)
            return self._save_tokens(response, previous=value)["access_token"]

    def status(self):
        try:
            value = self._load()
            expires = float(value.get("expires_at", 0))
            return {"signed_in": bool(value.get("refresh_token")), "expired": expires <= time.time(),
                    "tenant_id": self.tenant_id, "identity_id": value.get("identity_id"),
                    "scopes": value.get("scopes", ""), "interactive_login_required": not bool(value.get("refresh_token"))}
        except (ApiError, TypeError, ValueError):
            return {"signed_in": False, "interactive_login_required": True, "error": "Private sign-in is unavailable"}


def _component(value):
    if (not isinstance(value, str) or not value or value in (".", "..")
            or len(value) > 512 or any(ord(c) < 32 for c in value)):
        raise ApiError("An invalid Teams resource identifier was supplied")
    return urllib.parse.quote(value, safe="")


def _resource_segments(url):
    """Compare resources after one strict decode of each original path segment.

    A literal slash creates a segment boundary before decoding. An encoded
    slash remains part of an opaque identifier and can never become a new
    boundary. Colons and @ characters in real Teams IDs may be raw or encoded
    in Graph nextLink responses. Dot traversal, malformed escapes and encoded
    control/backslash characters are always rejected.
    """
    try:
        parts = []
        for raw in urllib.parse.urlsplit(url).path.split("/"):
            if re.search(r"%(?![0-9a-fA-F]{2})", raw):
                raise ValueError("malformed path escape")
            part = urllib.parse.unquote_to_bytes(raw).decode("utf-8", errors="strict")
            if part in (".", "..") or "\\" in part or any(ord(c) < 32 or ord(c) == 127 for c in part):
                raise ValueError("unsafe resource path")
            parts.append(part)
        return tuple(parts)
    except (ValueError, TypeError, UnicodeError):
        raise ApiError("Microsoft returned an invalid resource path") from None


def _subscription_expiration(value):
    try:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError("Invalid timestamp")
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or not value.endswith(("Z", "+00:00")):
            raise ValueError("UTC required")
    except (ValueError, TypeError, AttributeError):
        raise ApiError("Invalid subscription expiration") from None


class GraphClient:
    """Read lists completely or fail explicitly; never retry an uncertain POST."""

    def __init__(self, oauth, transport=None):
        self.oauth = oauth
        self.transport = transport or default_transport
        self._retry_not_before = 0
        self.expected_identity = None

    @staticmethod
    def _trusted(url):
        try:
            parsed = urllib.parse.urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname != "graph.microsoft.com"
                    or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment
                    or not parsed.path.startswith("/v1.0/") or "\\" in url or any(ord(c) < 32 for c in url)):
                raise ValueError("untrusted Graph URL")
        except (TypeError, ValueError):
            raise ApiError("Microsoft returned an untrusted pagination URL") from None
        return url

    def _request(self, path, text=None, *, method=None, payload=None, deadline=None):
        remaining = self._retry_not_before - time.monotonic()
        if remaining > 0:
            raise ApiError("Microsoft request deferred by Retry-After", status=429,
                           retry_after=max(1, int(remaining + 0.999)))
        url = self._trusted(path if path.startswith("https://") else GRAPH + path)
        _remaining_timeout(deadline)
        try:
            if deadline is not None and isinstance(self.oauth,OAuthClient):
                access=self.oauth.access_token(expected_identity=self.expected_identity,deadline=deadline)
            else:
                access=(self.oauth.access_token(expected_identity=self.expected_identity) if self.expected_identity is not None
                        else self.oauth.access_token())
        except ApiError as error:
            if self.expected_identity is not None and error.status in (400,401,403):
                raise ApiError('Channel sign-in needs renewal; ordinary chat access is unchanged',status=401) from None
            raise
        headers = {"Authorization": "Bearer " + access, "Accept": "application/json"}
        body = None
        if text is not None:
            if not isinstance(text, str) or not text.strip() or len(text) > 12000:
                raise ApiError("The reply must contain between 1 and 12000 characters")
            body = json.dumps({"body": {"contentType": "html", "content": teams_html(text)}}, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        operation = method or ("POST" if body else "GET")
        try:
            return _json_call(self.transport, operation, url, headers=headers, body=body,
                              write=operation in ("POST", "PATCH", "DELETE"), deadline=deadline)
        except ApiError as error:
            if error.status == 429:
                self._retry_not_before = time.monotonic() + max(1, error.retry_after or 60)
            raise

    def _list(self, path):
        results = []
        visited = set()
        byte_count = 0
        resource_path = _resource_segments(GRAPH + path)
        for _ in range(50):
            if path in visited:
                raise ApiError("Microsoft pagination repeated a page; conversation scan is incomplete")
            visited.add(path)
            value = self._request(path)
            byte_count += len(json.dumps(value).encode("utf-8"))
            if byte_count > 16 * 1024 * 1024:
                raise ApiError("Microsoft pagination exceeded the byte limit; conversation scan is incomplete")
            rows = value.get("value")
            if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
                raise ApiError("Microsoft returned an invalid message list")
            results.extend(rows)
            if len(results) > 5000:
                raise ApiError("Microsoft pagination exceeded the scan limit; conversation scan is incomplete")
            path = value.get("@odata.nextLink")
            if not path:
                return results
            if not isinstance(path, str):
                raise ApiError("Microsoft returned an invalid pagination URL")
            self._trusted(path)
            if _resource_segments(path) != resource_path:
                raise ApiError("Microsoft pagination changed conversation or resource")
        raise ApiError("Microsoft pagination exceeded the page limit; conversation scan is incomplete")

    def me(self):
        value = self._request("/me?$select=id,displayName,userPrincipalName,userType")
        expected = self.oauth.status().get("identity_id")
        if not expected or value.get("id") != expected:
            raise ApiError("Microsoft Graph identity does not match the signed-in user", status=403)
        return value

    def chats(self):
        return self._list("/me/chats?$top=50")

    def get_chat(self, chat_id):
        return self._request("/chats/" + _component(chat_id))

    def get_chat_message(self, chat_id, message_id):
        return self._request("/chats/" + _component(chat_id) + "/messages/" + _component(message_id))

    def get_channel_message(self, team_id, channel_id, parent_id, message_id=None):
        path = ("/teams/" + _component(team_id) + "/channels/" + _component(channel_id)
                + "/messages/" + _component(parent_id))
        if message_id is not None and message_id != parent_id:
            path += "/replies/" + _component(message_id)
        return self._request(path)

    @staticmethod
    def _message_path(destination, message_id):
        if not isinstance(destination, dict):
            raise ApiError('Invalid message destination')
        if destination.get('kind') == 'chat' and set(destination) == {'kind','chat_id'}:
            return '/chats/'+_component(destination['chat_id'])+'/messages/'+_component(message_id)
        if destination.get('kind') == 'channel' and set(destination) == {'kind','team_id','channel_id','parent_id'}:
            path='/teams/'+_component(destination['team_id'])+'/channels/'+_component(destination['channel_id'])+'/messages/'+_component(destination['parent_id'])
            if message_id != destination['parent_id']:
                path+='/replies/'+_component(message_id)
            return path
        raise ApiError('Invalid message destination')

    def message_hosted_contents(self, destination, message_id):
        # No HTML URL or caller-provided host becomes a bearer-token destination.
        value=self._request(self._message_path(destination,message_id)+'/hostedContents')
        rows=value.get('value')
        if not isinstance(rows,list) or any(not isinstance(item,dict) for item in rows):
            raise ApiError('Microsoft returned invalid message media')
        return rows[:3]

    def message_context(self, destination):
        """One bounded page for conversational context, never a full history scan."""
        if not isinstance(destination,dict):raise ApiError('Invalid message destination')
        if destination.get('kind')=='chat':
            # Validate destination shape with the same canonical path builder.
            path=self._message_path(destination,'context').rsplit('/',1)[0]+'?$top=50&$orderby=lastModifiedDateTime%20desc'
        else:
            path=self._message_path(destination,destination.get('parent_id'))+'/replies?$top=50'
        value=self._request(path)
        rows=value.get('value')
        if not isinstance(rows,list) or any(not isinstance(item,dict) for item in rows):
            raise ApiError('Microsoft returned invalid conversation context')
        return rows[:50]

    def message_hosted_content(self, destination, message_id, hosted_id):
        from .conversation import MAX_IMAGE_BYTES, IMAGE_TYPES
        remaining=self._retry_not_before-time.monotonic()
        if remaining>0:
            raise ApiError('Microsoft request deferred by Retry-After',status=429,retry_after=max(1,int(remaining+0.999)))
        url=self._trusted(GRAPH+self._message_path(destination,message_id)+'/hostedContents/'+_component(hosted_id)+'/$value')
        try:
            status,headers,data=self.transport('GET',url,headers={'Authorization':'Bearer '+self.oauth.access_token(),'Accept':', '.join(IMAGE_TYPES)},body=None,timeout=30)
        except ApiError as error:
            if error.status==429:
                self._retry_not_before=time.monotonic()+max(1,error.retry_after or 60)
            raise ApiError('Microsoft image request failed',status=error.status,retry_after=error.retry_after) from None
        except Exception:
            raise ApiError('Microsoft image request did not complete') from None
        if type(status) is not int or not isinstance(headers,dict) or not isinstance(data,bytes):
            raise ApiError('Microsoft returned an invalid image response')
        if status==429:
            retry=_retry_after(headers)
            self._retry_not_before=time.monotonic()+max(1,retry or 60)
        if not 200<=status<300:
            raise ApiError('Microsoft image is unavailable',status=status,retry_after=_retry_after(headers))
        if not data or len(data)>MAX_IMAGE_BYTES:
            raise ApiError('Microsoft image exceeded the size limit')
        mime=next((str(v).split(';',1)[0].strip().lower() for k,v in headers.items() if k.lower()=='content-type'),'')
        if mime not in IMAGE_TYPES:
            raise ApiError('Microsoft image format is unsupported')
        return data,mime

    def set_message_reaction(self, destination, message_id, reaction):
        from .conversation import REACTIONS
        if reaction not in REACTIONS:
            raise ApiError('Invalid message reaction')
        return self._request(self._message_path(destination,message_id)+'/setReaction',method='POST',payload={'reactionType':reaction})

    def subscriptions(self):
        return self._list("/subscriptions")

    def create_subscription(self, resource, notification_url, client_state, expiration, lifecycle_url):
        # Import lazily: the notification parser shares these fixed Graph methods.
        from .webhooks import subscription_resource, validate_webhook
        try:
            # This is a JSON resource expression, not an HTTP request path.
            # Keep Teams' ':'/'@' identifiers in the documented literal form.
            # The strict subscription parser rejects separators/control data;
            # internal subscription keys remain encoded for stable ownership.
            canonical = urllib.parse.unquote(subscription_resource(resource))
            callback = validate_webhook({"webhook": {"public_url": notification_url}})["public_url"]
        except ValueError:
            raise ApiError("Invalid subscription resource or callback") from None
        if not callback or lifecycle_url != callback:
            raise ApiError("A single approved subscription callback is required")
        if not isinstance(client_state, str) or not 32 <= len(client_state) <= 128:
            raise ApiError("Invalid subscription client state")
        _subscription_expiration(expiration)
        return self._request("/subscriptions", method="POST", payload={
            "changeType": "created,updated", "resource": canonical, "notificationUrl": callback,
            "lifecycleNotificationUrl": callback, "includeResourceData": False,
            "clientState": client_state, "expirationDateTime": expiration})

    def renew_subscription(self, subscription_id, expiration):
        _subscription_expiration(expiration)
        return self._request("/subscriptions/" + _component(subscription_id), method="PATCH",
                             payload={"expirationDateTime": expiration})

    def delete_subscription(self, subscription_id):
        return self._request("/subscriptions/" + _component(subscription_id), method="DELETE")

    def members(self, chat_id):
        # This endpoint rejects OData query options, including $top.
        return self._list("/chats/" + _component(chat_id) + "/members")

    def messages(self, chat_id, since=None):
        """Fetch newest-modified first, optionally after a trusted UTC watermark.

        ``since`` is an RFC3339 string ending in ``Z`` or ``+00:00``. Parsing
        and reserializing the timestamp prevents caller-supplied OData clauses.
        The caller applies overlap and durable per-message deduplication.
        """
        parameters = {"$top": "50", "$orderby": "lastModifiedDateTime desc"}
        if since is not None:
            try:
                if (not isinstance(since, str) or len(since) > 40 or "T" not in since
                        or not since.endswith(("Z", "+00:00"))):
                    raise ValueError("invalid UTC timestamp")
                stamp = datetime.fromisoformat(since.replace("Z", "+00:00"))
                if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
                    raise ValueError("invalid UTC timezone")
                canonical = stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            except (ValueError, TypeError, AttributeError):
                raise ApiError("The message watermark must be an RFC3339 UTC timestamp") from None
            parameters["$filter"] = "lastModifiedDateTime gt " + canonical
        return self._list("/chats/" + _component(chat_id) + "/messages?" + urllib.parse.urlencode(parameters))

    def send_chat(self, chat_id, text):
        return self._request("/chats/" + _component(chat_id) + "/messages", text)

    def send_chat_reply(self, chat_id, source_id, text):
        """Reply to the exact incoming message using Teams' native quote action.

        Keep this a single write: an uncertain or rejected quote must never
        turn into a second, uncorrelated message through an automatic fallback.
        """
        chat = _component(chat_id)
        _component(source_id)
        if not isinstance(text, str) or not text.strip() or len(text) > 12000:
            raise ApiError("The reply must contain between 1 and 12000 characters")
        return self._request("/chats/" + chat + "/messages/replyWithQuote", payload={
            "messageIds": [source_id],
            "replyMessage": {"body": {"contentType": "html", "content": teams_html(text)}},
        })

    def channel_metadata_page(self, kind, team_id=None, channel_id=None, *, continuation=None, deadline=None):
        """One wire page only; the caller owns bounded resumable enumeration."""
        if kind=='teams':path='/me/joinedTeams'
        elif kind=='channels':path='/teams/'+_component(team_id)+'/channels'
        elif kind=='members':path='/teams/'+_component(team_id)+'/channels/'+_component(channel_id)+'/allMembers'
        else:raise ApiError('Invalid channel metadata source')
        url=GRAPH+path
        if continuation is not None:
            self._trusted(continuation)
            if _resource_segments(continuation)!=_resource_segments(url):
                raise ApiError('Microsoft metadata pagination changed resource')
            url=continuation
        value=self._request(url,deadline=deadline)
        rows=value.get('value')
        if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
            raise ApiError('Microsoft returned invalid channel metadata')
        next_link=value.get('@odata.nextLink')
        if next_link is not None:
            if not isinstance(next_link,str) or not next_link:raise ApiError('Invalid channel metadata continuation')
            self._trusted(next_link)
            if _resource_segments(next_link)!=_resource_segments(url):
                raise ApiError('Microsoft metadata pagination changed resource')
        return {'rows':rows,'next':next_link}

    def joined_teams(self):
        return self._list("/me/joinedTeams")

    def channels(self, team_id):
        return self._list("/teams/" + _component(team_id) + "/channels")

    def channel_members(self, team_id, channel_id):
        """Include indirect shared-channel participants for tenant verification."""
        return self._list("/teams/" + _component(team_id) + "/channels/" + _component(channel_id) + "/allMembers")

    def channel_messages(self, team_id, channel_id):
        return self._list("/teams/" + _component(team_id) + "/channels/" + _component(channel_id) + "/messages?$top=50")

    def channel_window(self, team_id, channel_id, since, *, deadline=None):
        """Read a complete bounded recent reply-chain window or fail explicitly.

        Channel roots are sorted by the modification time of the whole chain.
        Graph supports top/expand here, not date filters or custom ordering.
        """
        window_end = time.monotonic() + CHANNEL_WINDOW_SECONDS
        deadline = window_end if deadline is None else min(deadline, window_end)

        def stamp(value):
            if not isinstance(value, str) or len(value)>48:raise ApiError('Invalid channel recovery timestamp')
            try:
                parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
                if parsed.tzinfo is None:raise ValueError('Timezone required')
                return parsed.astimezone(timezone.utc)
            except (ValueError,TypeError,OverflowError):raise ApiError('Invalid channel recovery timestamp') from None
        boundary=stamp(since)
        path='/teams/'+_component(team_id)+'/channels/'+_component(channel_id)+'/messages'
        resource=_resource_segments(GRAPH+path)
        next_path=path+'?'+urllib.parse.urlencode({'$top':50,'$expand':'replies'})
        visited=set(); roots=[]; pages=0; total_bytes=0; rows=0
        def read(url, expected):
            nonlocal pages,total_bytes
            if pages>=16 or not isinstance(url,str) or url in visited:
                raise ApiError('Channel recovery exceeded its bounded window; cursor retained')
            absolute=self._trusted(url if url.startswith('https://') else GRAPH+url)
            if _resource_segments(absolute)!=expected:raise ApiError('Channel pagination changed resource')
            visited.add(url);pages+=1
            value=self._request(url, deadline=deadline)
            _remaining_timeout(deadline)
            total_bytes+=len(json.dumps(value).encode())
            if total_bytes>8*1024*1024:raise ApiError('Channel recovery exceeded the byte limit; cursor retained')
            items=value.get('value')
            if not isinstance(items,list) or any(not isinstance(item,dict) for item in items):
                raise ApiError('Microsoft returned an invalid channel recovery page')
            return value,items
        for _ in range(4):
            page,items=read(next_path,resource)
            for root in items:
                rows+=1
                if rows>800:raise ApiError('Channel recovery exceeded the message limit; cursor retained')
                if not isinstance(root.get('id'),str) or not isinstance(root.get('replies'),list):
                    raise ApiError('Microsoft omitted complete channel reply expansion; cursor retained')
                replies=list(root['replies'])
                if any(not isinstance(item,dict) for item in replies):raise ApiError('Invalid channel reply expansion')
                reply_next=root.get(('replies'+'@'+'odata.nextLink'))
                if reply_next is not None and not isinstance(reply_next,str):raise ApiError('Invalid channel reply continuation')
                reply_resource=_resource_segments(GRAPH+path+'/'+_component(root['id'])+'/replies')
                for _reply_page in range(4):
                    if not reply_next:break
                    reply_page,extra=read(reply_next,reply_resource)
                    replies.extend(extra)
                    reply_next=reply_page.get('@odata.nextLink')
                    if reply_next is not None and not isinstance(reply_next,str):raise ApiError('Invalid channel reply continuation')
                if reply_next:raise ApiError('Channel reply continuation is incomplete; cursor retained')
                rows+=len(replies)
                if rows>800:raise ApiError('Channel recovery exceeded the message limit; cursor retained')
                changed=max(stamp(item.get('lastModifiedDateTime') or item.get('createdDateTime'))
                            for item in [root,*replies])
                if changed<=boundary:
                    _remaining_timeout(deadline)
                    return roots
                roots.append({**root,'replies':replies})
            next_path=page.get('@odata.nextLink')
            if next_path is not None and not isinstance(next_path,str):raise ApiError('Invalid channel root continuation')
            if not next_path:
                _remaining_timeout(deadline)
                return roots
        raise ApiError('Channel recovery root continuation is incomplete; cursor retained')

    def channel_replies(self, team_id, channel_id, parent_id):
        return self._list("/teams/" + _component(team_id) + "/channels/" + _component(channel_id)
                          + "/messages/" + _component(parent_id) + "/replies?$top=50")

    def send_channel(self, team_id, channel_id, parent_id, text):
        return self._request("/teams/" + _component(team_id) + "/channels/" + _component(channel_id)
                             + "/messages/" + _component(parent_id) + "/replies", text)
