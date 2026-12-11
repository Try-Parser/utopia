"""Read-only source records and the bounded file, Git and HTTP helpers every evidence reader shares.

A leaf module: it imports no other assistant module that reads evidence, so readers (knowledge, browser,
work activity, Atlassian and native modules) can share these helpers without importing each other.
"""

from dataclasses import dataclass
import json
import os
from pathlib import PurePosixPath
import queue
import re
import stat
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from .owned_process import owned_process
from .privacy import contains_sensitive_material, contains_sensitive_configuration
from .resource_limits import GIT_OUTPUT_BYTES


MAX_JSON = 512 * 1024
MAX_FILE = 128 * 1024
MAX_TEXT = 2800
EXTENSIONS = {".py", ".java", ".kt", ".js", ".jsx", ".ts", ".tsx", ".md", ".rst", ".sql", ".go", ".rs", ".cs", ".html", ".css", ".scss", ".xml", ".json", ".txt"}
EXCLUDED_PARTS = {".git", ".claude", ".codex", ".cursor", ".ssh", ".aws", ".azure", ".idea", ".vscode", "node_modules", "vendor", "dist", "build", "target", "coverage", "__pycache__", ".venv", "venv", "logs", "sessions", "transcripts", "memory", "memories", "artifacts", ".task-runs", "credentials", "secrets", "private"}
EXCLUDED_NAMES = {"agents.md", "claude.md", "memory.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,20}$")
SPACE_KEY = re.compile(r"^[A-Za-z0-9_]{1,255}$")
ISSUE = re.compile(r"\b([A-Z][A-Z0-9_]{0,20}-[1-9][0-9]{0,10})\b")
STOP_WORDS = {"the", "and", "for", "this", "that", "with", "from", "what", "when", "where", "which", "how", "can", "you", "our", "does", "have", "please", "about", "could", "would", "should", "tell", "why", "are", "was", "not", "into", "its", "all", "any", "your", "project"}
SECRET_LINE = re.compile(r"(?i)(?:api[_-]?(?:key|token)|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|client[_-]?secret|authorization)\s*[:=]\s*[^\r\n]{6,}|<(?:password|token|secret|apikey)>[^<]+|[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@|(?:bearer|basic)\s+[A-Za-z0-9+/=_-]{12,}|-----BEGIN [^-]*PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})\b|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
EMAIL = re.compile(r"\b[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    text: str
    url: str
    origin: str


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Redirect refused")


def get_json(url, headers, max_bytes, allow_list=False):
    request = urllib.request.Request(url, headers=headers, method="GET")
    # Disable environment proxy settings so credentials are sent only to the
    # configured TLS origin, never to a workstation HTTP proxy by accident.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=12) as response:
        if response.status != 200:
            raise ValueError("Unexpected response")
        content_type = response.headers.get_content_type()
        if content_type != "application/json":
            raise ValueError("Expected JSON")
        if int(response.headers.get("Content-Length", "0")) > max_bytes:
            raise ValueError("Response too large")
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Response too large")
    value = json.loads(data)
    if not isinstance(value, dict) and not (allow_list and isinstance(value, list)):
        raise ValueError("Expected JSON object")
    return value


def clean(value, limit=MAX_TEXT):
    """Minimize source payloads, omitting credential-looking lines and email PII."""
    text = str(value or "")[:MAX_FILE]
    if contains_sensitive_configuration(text) and (re.search(r"[:=]\s*[|>]|:[ \t]*[\r\n]", text) or '<![CDATA[' in text or re.search(r"<[A-Za-z_][^>]*>[^<]*[\r\n]", text)):
        return "[redacted sensitive source]"
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", "[redacted private key]", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    lines = ["[redacted sensitive line]" if SECRET_LINE.search(line) or contains_sensitive_material(line) else EMAIL.sub("[email]", line) for line in text.splitlines()]
    return "\n".join(lines)[:limit]


def query_tokens(question):
    return list(dict.fromkeys(word.lower() for word in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,40}", question[:1600]) if word.lower() not in STOP_WORDS))[:10]


def has_symlink(path):
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            return True
        try:
            if getattr(part.stat(follow_symlinks=False), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return True
        except FileNotFoundError:
            continue
    return False


def eligible(path):
    parts = PurePosixPath(path).parts
    if not parts or any(item in ("", ".", "..") for item in parts) or path.startswith("/") or "\\" in path or ":" in path:
        return False
    lower = [item.lower() for item in parts]
    name = lower[-1]
    return not any(item in EXCLUDED_PARTS or item.startswith(".env") for item in lower) and name not in EXCLUDED_NAMES and not re.search(r"(?:credential|secret|token|password|private[-_]?key|session|transcript)", name) and PurePosixPath(name).suffix in EXTENSIONS


def read_file(file, root, limit):
    """Bounded read with link/identity checks before and after opening."""
    expected = file.resolve()
    if has_symlink(file) or not expected.is_relative_to(root.resolve()):
        raise ValueError("Unsafe file")
    descriptor = os.open(file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        current = file.stat(follow_symlinks=False)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino) or has_symlink(file):
            raise ValueError("Unsafe file identity")
        data = stream.read(limit + 1)
        current = file.stat(follow_symlinks=False)
        if len(data) > limit or file.resolve() != expected or has_symlink(file) or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("File changed during read")
        return data


def git_output(command, environment, limit, timeout=10):
    """Capture bounded fixed-command output, including while a child is running."""
    chunks = queue.Queue(maxsize=2)
    stopped = threading.Event()
    reader = process = None
    deadline = time.monotonic() + timeout

    def read(stream):
        try:
            while not stopped.is_set():
                chunk = stream.read(65536)
                while not stopped.is_set():
                    try:
                        chunks.put((chunk, False), timeout=.05)
                        break
                    except queue.Full:
                        pass
                if not chunk:
                    return
        except (OSError, ValueError):
            while not stopped.is_set():
                try:
                    chunks.put((b'', True), timeout=.05)
                    return
                except queue.Full:
                    pass

    try:
        with owned_process(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=environment,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            reader = threading.Thread(target=read, args=(process.stdout,), name='teams-git-output', daemon=True)
            try:
                try:
                    reader.start()
                except RuntimeError:
                    raise OSError('Git output reader could not start') from None
                output = bytearray()
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    try:
                        chunk, failed = chunks.get(timeout=remaining)
                    except queue.Empty:
                        raise subprocess.TimeoutExpired(command, timeout) from None
                    if failed:
                        raise OSError('Git output could not be read')
                    if not chunk:
                        break
                    if len(output) + len(chunk) > limit:
                        raise ValueError('Git output exceeds limit')
                    output.extend(chunk)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                result = process.wait(timeout=remaining)
                if result:
                    raise subprocess.CalledProcessError(result, command)
                return bytes(output)
            finally:
                stopped.set()
        # owned_process closes the complete descendant tree before joining pipes.
    finally:
        stopped.set()
        try:
            if reader is not None and reader.ident is not None:
                reader.join(timeout=2)
        finally:
            if process is not None and process.stdout is not None:
                process.stdout.close()


def git(root, *args, limit=GIT_OUTPUT_BYTES):
    # These fixed read-only subcommands do not invoke hooks, external diff or
    # checkout filters. Disable fsmonitor and lazy fetching of missing objects.
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0"})
    command = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, "-C", str(root), *args]
    return git_output(command, environment, min(limit, GIT_OUTPUT_BYTES))


def bitbucket_origin(value):
    value = value.strip()
    if value.startswith("git@bitbucket.org:"):  # ai-department-allow: email — public Git SSH username/host syntax.
        value = "https://bitbucket.org/" + value.split(":", 1)[1]
    parts = urllib.parse.urlsplit(value)
    path = parts.path.removesuffix(".git").strip("/")
    if parts.scheme not in ("https", "ssh") or parts.hostname != "bitbucket.org" or parts.port not in (None, 443, 22) or parts.query or parts.fragment or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path):
        return ""
    return "https://bitbucket.org/" + path
