"""Owned, temporary HTTPS relay for the notification receiver only.

No relay is created by importing this module or constructing QuickTunnel. The
worker first binds its own receiver, then calls start. Child output is parsed as
data and is never returned to logs or executed.
"""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from .win32_types import JOB_TYPES


RELEASE_API = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
DOWNLOAD_LIMIT = 100 * 1024 * 1024
METADATA_LIMIT = 2 * 1024 * 1024
REDIRECT_HOSTS = frozenset(("github.com", "api.github.com", "release-assets.githubusercontent.com",
                            "objects.githubusercontent.com"))
LOG_RECORD = re.compile(rb"^(?:\d{4}-\d{2}-\d{2}T[0-9:.+\-]+Z?\s+)?INF\s+(.*)$")
HEALTH_RECORD = re.compile(rb"^\d{4}-\d{2}-\d{2}T[0-9:.+\-]+Z?\s+(INF|ERR|WRN)\s+(.*)$")
SUCCESS_BANNER = re.compile(rb"\|\s*Your quick Tunnel has been created! Visit it at \(it may take some time to be reachable\):\s*\|")
CREATED_URL = re.compile(rb"\|\s*https://([a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com)\s*\|")
RESERVED_HOSTS = frozenset(("api", "api-v2", "www", "tunnel", "edge", "metrics", "update"))


class RelayError(ValueError):
    """A deliberately redacted failure suitable for desktop status."""


def _download_url(url):
    try:
        value = urllib.parse.urlsplit(url)
        if (value.scheme != "https" or value.hostname not in REDIRECT_HOSTS or value.username
                or value.password or value.port not in (None, 443) or value.fragment
                or any(ord(c) < 33 or ord(c) > 126 for c in url)):
            raise ValueError("Invalid download URL")
    except (ValueError, TypeError):
        raise RelayError("Relay download redirected outside official release hosts") from None
    return url


class OfficialRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _download_url(newurl))


def _read(url, limit, *, opener=None, clock=time.monotonic):
    """Bound redirects, total bytes and total duration; never send local secrets."""
    opener = opener or urllib.request.build_opener(OfficialRedirects())
    request = urllib.request.Request(_download_url(url), headers={"User-Agent": "Utopia-Teams-Desktop",
                                                                "Accept": "application/vnd.github+json"})
    deadline = clock() + 90
    try:
        with opener.open(request, timeout=15) as response:
            _download_url(response.geturl())
            data = bytearray()
            while True:
                if clock() > deadline:
                    raise RelayError("Relay download timed out")
                block = response.read(min(65536, limit + 1 - len(data)))
                if not block:
                    return bytes(data)
                data.extend(block)
                if len(data) > limit:
                    raise RelayError("Relay download exceeded its size limit")
    except RelayError:
        raise
    except Exception:
        raise RelayError("Official relay download is unavailable; install cloudflared or try again") from None


def executable(private_dir, *, system=None, machine=None, which=shutil.which, fetch=_read):
    """Use an installed binary, or an official release verified before execution."""
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    name = "cloudflared.exe" if system == "Windows" else "cloudflared"
    # Do not resolve an executable from the current working directory.
    search = os.pathsep.join(p for p in os.environ.get("PATH", os.defpath).split(os.pathsep)
                             if p and Path(p).is_absolute() and Path(p).resolve() != Path.cwd().resolve())
    installed = which(name, path=search)
    if installed:
        path = Path(installed)
        if path.is_absolute() and path.is_file() and not path.is_symlink():
            return path
        raise RelayError("Installed cloudflared path is invalid")
    if system != "Windows" or machine not in ("amd64", "x86_64", "x86", "i386", "i686"):
        raise RelayError("Install an official cloudflared binary for this system first")
    asset_name = "cloudflared-windows-" + ("amd64" if machine in ("amd64", "x86_64") else "386") + ".exe"
    try:
        release = json.loads(fetch(RELEASE_API, METADATA_LIMIT))
        tag = release["tag_name"]
        if not re.fullmatch(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,3}", tag):
            raise ValueError("Invalid release tag")
        matches = [a for a in release["assets"] if a.get("name") == asset_name]
        if len(matches) != 1:
            raise ValueError("Missing release asset")
        asset = matches[0]
        digest = asset["digest"]
        if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                or type(asset.get("size")) is not int or not 0 < asset["size"] <= DOWNLOAD_LIMIT):
            raise ValueError("Unverified release")
        url = "https://github.com/cloudflare/cloudflared/releases/download/" + tag + "/" + asset_name
        if asset["browser_download_url"] != url:
            raise ValueError("Unexpected release URL")
        directory = Path(private_dir) / "relay"
        if directory.is_symlink():
            raise ValueError("Invalid relay directory")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = directory / (tag + "-" + asset_name)
        if target.is_symlink():
            raise ValueError("Invalid relay executable")
        expected = digest.split(":", 1)[1]
        if target.exists():
            if target.stat().st_size == asset["size"] and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
                return target
            target.unlink()
        payload = fetch(url, DOWNLOAD_LIMIT)
        if len(payload) != asset["size"] or hashlib.sha256(payload).hexdigest() != expected:
            raise ValueError("Relay checksum mismatch")
        fd, temporary_name = tempfile.mkstemp(prefix="relay-", suffix=".download", dir=directory)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(payload)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target
    except RelayError:
        raise
    except Exception:
        raise RelayError("Official relay release could not be verified; nothing was executed") from None


def _windows_job_types():
    """Compatibility accessor for the process-wide immutable ABI catalog."""
    return JOB_TYPES


class _WindowsJob:
    """A suspended child joins a kill-on-close job before any network work."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        self.api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self.api.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.api.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        self.api.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self.api.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.api.OpenThread.restype = wintypes.HANDLE
        self.api.ResumeThread.argtypes = (wintypes.HANDLE,)
        self.api.ResumeThread.restype = wintypes.DWORD

        Extended, _, _ = _windows_job_types()
        self.handle = self.api.CreateJobObjectW(None, None)
        settings = Extended()
        settings.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.handle or not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(settings), ctypes.sizeof(settings)):
            self.close()
            raise RelayError("Windows could not protect the relay process lifetime")

    def attach_and_resume(self, process):
        ctypes = self.ctypes
        from ctypes import wintypes

        _, ThreadEntry, ThreadEntryPointer = _windows_job_types()
        self.api.Thread32First.argtypes = (wintypes.HANDLE, ThreadEntryPointer)
        self.api.Thread32Next.argtypes = (wintypes.HANDLE, ThreadEntryPointer)
        if not self.api.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(process._handle))):
            raise RelayError("Windows could not bind the relay to its worker")
        snapshot = self.api.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
        if snapshot == wintypes.HANDLE(-1).value:
            raise RelayError("Windows could not start the managed relay")
        try:
            entry = ThreadEntry()
            entry.size = ctypes.sizeof(entry)
            found = self.api.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.pid == process.pid:
                    thread = self.api.OpenThread(2, False, entry.tid)  # THREAD_SUSPEND_RESUME
                    if not thread:
                        raise RelayError("Windows could not start the managed relay")
                    try:
                        if self.api.ResumeThread(thread) == 0xFFFFFFFF:
                            raise RelayError("Windows could not start the managed relay")
                        return
                    finally:
                        self.api.CloseHandle(thread)
                found = self.api.Thread32Next(snapshot, ctypes.byref(entry))
            raise RelayError("Windows could not find the managed relay thread")
        finally:
            self.api.CloseHandle(snapshot)

    def close(self):
        if getattr(self, "handle", None):
            self.api.CloseHandle(self.handle)
            self.handle = None


class QuickTunnel:
    def __init__(self, private_dir, *, resolve=executable, popen=subprocess.Popen, job_factory=_WindowsJob):
        self.private_dir = Path(private_dir)
        self.resolve = resolve
        self.popen = popen
        self.job_factory = job_factory
        self.process = None
        self.job = None
        self.thread = None
        self.ready = threading.Event()
        self.url = None
        self._closed = False
        self._health_lock = threading.Lock()
        self._connections = set()
        self._health_state = "connecting"
        self._generation = 0
        self._disconnected_since = time.monotonic()

    def _health_record(self, line):
        record = HEALTH_RECORD.fullmatch(line.rstrip(b"\r"))
        if not record:
            return
        severity, content = record.groups()
        index = re.search(rb"(?:^| )connIndex=([0-3])(?: |$)", content)
        if not index:
            return
        connected = severity == b"INF" and content.startswith(b"Registered tunnel connection ")
        disconnected = ((severity == b"ERR" and content.startswith((b"Connection terminated ", b"Serve tunnel error ")))
                        or (severity in (b"INF", b"WRN") and content.startswith(b"Unregistered tunnel connection ")))
        if not connected and not disconnected:
            return
        with self._health_lock:
            was_disconnected = self._health_state == "disconnected"
            if connected:
                self._connections.add(index.group(1))
                self._health_state = "connected"
                self._disconnected_since = None
                if was_disconnected:
                    self._generation += 1
            else:
                self._connections.discard(index.group(1))
                if not self._connections:
                    self._health_state = "disconnected"
                    if self._disconnected_since is None:
                        self._disconnected_since = time.monotonic()

    def connection_status(self):
        with self._health_lock:
            return {"state": self._health_state, "generation": self._generation,
                    "disconnected_seconds": (max(0, time.monotonic() - self._disconnected_since)
                                             if self._disconnected_since is not None else 0)}

    def start(self, port, *, timeout=45):
        if type(port) is not int or not 1024 <= port <= 65535 or self.process or self._closed:
            raise RelayError("Invalid relay start")
        if platform.system() != "Windows":
            raise RelayError("Managed automatic relay requires Windows")
        try:
            binary = self.resolve(self.private_dir)
            directory = self.private_dir / "relay"
            if directory.is_symlink():
                raise RelayError("Invalid relay directory")
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            config = directory / "empty-config.yml"
            if config.is_symlink():
                raise RelayError("Invalid relay configuration")
            config.write_text("{}\n", encoding="utf-8")
            command = [str(binary), "tunnel", "--config", str(config), "--no-autoupdate",
                       "--url", "http://127.0.0.1:" + str(port), "--protocol", "http2",
                       "--metrics", "127.0.0.1:0", "--loglevel", "info"]
            allowed_environment = {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP",
                                   "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS"}
            environment = {key: value for key, value in os.environ.items() if key.upper() in allowed_environment}
            environment.update(HOME=str(directory), USERPROFILE=str(directory))
            self.job = self.job_factory()
            self.process = self.popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, shell=False, cwd=str(directory), env=environment,
                                      creationflags=0x08000000 | 0x00000004)  # NO_WINDOW | SUSPENDED
            self.job.attach_and_resume(self.process)
            self.thread = threading.Thread(target=self._read_output, daemon=True)
            self.thread.start()
            if not self.ready.wait(max(0, min(timeout, 60))) or not self.url or not self.alive():
                raise RelayError("Automatic HTTPS relay could not connect; check the network or use a manual callback")
            return self.url
        except Exception as error:
            self.close()
            if isinstance(error, RelayError):
                raise
            raise RelayError("Automatic HTTPS relay could not start") from None

    def _read_output(self):
        buffer = b""
        dropping = False
        awaiting_url = False

        def line_received(line):
            nonlocal awaiting_url
            self._health_record(line)
            record = LOG_RECORD.fullmatch(line.rstrip(b"\r"))
            content = record.group(1).strip() if record else b""
            if SUCCESS_BANNER.fullmatch(content):
                awaiting_url = True
                return
            if awaiting_url:
                # The created hostname is the boxed line immediately after the
                # success announcement, never a URL from a request/error log.
                match = CREATED_URL.fullmatch(content)
                awaiting_url = False
                if match and not self.url:
                    host = match.group(1).decode("ascii")
                    label = host.split(".", 1)[0]
                    if label not in RESERVED_HOSTS and not label.startswith("api-"):
                        self.url = "https://" + host + "/teams/notifications"
                        self.ready.set()

        try:
            while self.process and self.process.stdout:
                chunk = os.read(self.process.stdout.fileno(), 4096)
                if not chunk:
                    break
                if dropping:
                    boundary = chunk.find(b"\n")
                    if boundary < 0:
                        continue
                    chunk = chunk[boundary + 1:]
                    dropping = False
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if len(line) <= 4096:
                        line_received(line)
                    else:
                        awaiting_url = False
                if len(buffer) > 4096:
                    buffer = b""
                    dropping = True
                    awaiting_url = False
            if buffer and not dropping:
                line_received(buffer)
        except (OSError, ValueError):
            pass
        finally:
            self.ready.set()

    def alive(self):
        return bool(not self._closed and self.process and self.process.poll() is None)

    def close(self):
        self._closed = True
        # Close the job first: this covers descendants and remains effective
        # when the worker is killed without running this cleanup.
        if self.job:
            self.job.close()
        if self.process:
            try:
                if self.process.poll() is None:
                    self.process.terminate()
                self.process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.process.kill()
                    self.process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if self.process.stdout:
                self.process.stdout.close()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
