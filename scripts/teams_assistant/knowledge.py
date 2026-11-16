"""Bounded read-only project evidence for the local Teams assistant.

The optional transport is ``transport(url, headers, max_bytes) -> dict``. It
represents one GET, must not follow redirects, and must enforce max_bytes. The
default implementation does both. Injection is for deterministic offline tests;
the worker never accepts transport or configuration from a Teams message.
"""

from dataclasses import dataclass
import base64
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import queue
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .privacy import contains_sensitive_material, contains_sensitive_configuration
from .source_code import sanitize_work_code
from .resource_limits import GIT_OUTPUT_BYTES
from .owned_process import owned_process


MAX_JSON = 512 * 1024
MAX_FILE = 128 * 1024
MAX_TOTAL = 4 * 1024 * 1024
MAX_FILES = 2000
MAX_SOURCES = 12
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Redirect refused")


def _get_json(url, headers, max_bytes, allow_list=False):
    request = urllib.request.Request(url, headers=headers, method="GET")
    # Disable environment proxy settings so credentials are sent only to the
    # configured TLS origin, never to a workstation HTTP proxy by accident.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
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


def _clean(value, limit=MAX_TEXT):
    """Minimize source payloads, omitting credential-looking lines and email PII."""
    text = str(value or "")[:MAX_FILE]
    if contains_sensitive_configuration(text) and (re.search(r"[:=]\s*[|>]|:[ \t]*[\r\n]", text) or '<![CDATA[' in text or re.search(r"<[A-Za-z_][^>]*>[^<]*[\r\n]", text)):
        return "[redacted sensitive source]"
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", "[redacted private key]", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    lines = ["[redacted sensitive line]" if SECRET_LINE.search(line) or contains_sensitive_material(line) else EMAIL.sub("[email]", line) for line in text.splitlines()]
    return "\n".join(lines)[:limit]


def _tokens(question):
    return list(dict.fromkeys(word.lower() for word in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,40}", question[:1600]) if word.lower() not in STOP_WORDS))[:10]


def _site(value):
    parts = urllib.parse.urlsplit(str(value or ""))
    if parts.scheme != "https" or not parts.hostname or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net", parts.hostname):
        raise ValueError("An approved Atlassian HTTPS origin is required")
    if parts.username or parts.password or parts.port not in (None, 443) or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("Invalid Atlassian origin")
    return "https://" + parts.hostname


def _has_symlink(path):
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            return True
        try:
            if getattr(part.stat(follow_symlinks=False), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return True
        except FileNotFoundError:
            continue
    return False


def _eligible(path):
    parts = PurePosixPath(path).parts
    if not parts or any(item in ("", ".", "..") for item in parts) or path.startswith("/") or "\\" in path or ":" in path:
        return False
    lower = [item.lower() for item in parts]
    name = lower[-1]
    return not any(item in EXCLUDED_PARTS or item.startswith(".env") for item in lower) and name not in EXCLUDED_NAMES and not re.search(r"(?:credential|secret|token|password|private[-_]?key|session|transcript)", name) and PurePosixPath(name).suffix in EXTENSIONS


def _read_file(file, root, limit):
    """Bounded read with link/identity checks before and after opening."""
    expected = file.resolve()
    if _has_symlink(file) or not expected.is_relative_to(root.resolve()):
        raise ValueError("Unsafe file")
    descriptor = os.open(file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        current = file.stat(follow_symlinks=False)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino) or _has_symlink(file):
            raise ValueError("Unsafe file identity")
        data = stream.read(limit + 1)
        current = file.stat(follow_symlinks=False)
        if len(data) > limit or file.resolve() != expected or _has_symlink(file) or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("File changed during read")
        return data


def _git_output(command, environment, limit, timeout=10):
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


def _git(root, *args, limit=GIT_OUTPUT_BYTES):
    # These fixed read-only subcommands do not invoke hooks, external diff or
    # checkout filters. Disable fsmonitor and lazy fetching of missing objects.
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0"})
    command = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, "-C", str(root), *args]
    return _git_output(command, environment, min(limit, GIT_OUTPUT_BYTES))


def _bitbucket_origin(value):
    value = value.strip()
    if value.startswith("git@bitbucket.org:"):  # ai-department-allow: email — public Git SSH username/host syntax.
        value = "https://bitbucket.org/" + value.split(":", 1)[1]
    parts = urllib.parse.urlsplit(value)
    path = parts.path.removesuffix(".git").strip("/")
    if parts.scheme not in ("https", "ssh") or parts.hostname != "bitbucket.org" or parts.port not in (None, 443, 22) or parts.query or parts.fragment or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path):
        return ""
    return "https://bitbucket.org/" + path


def _adf(value, budget=12000, *, with_coverage=False):
    """Only visible text from Jira ADF, not embedded URLs/user metadata."""
    chunks = []
    stack = [value]
    nodes = 0
    limited = False
    while stack and nodes < 2000 and sum(map(len, chunks)) < budget:
        item = stack.pop()
        nodes += 1
        if isinstance(item, str):
            limited = limited or len(item) > budget
            chunks.append(item[:budget])
        elif isinstance(item, list):
            limited = limited or len(item) > 200
            stack.extend(reversed(item[:200]))
        elif isinstance(item, dict):
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                limited = limited or len(item['text']) > budget
                chunks.append(item["text"][:budget])
            elif isinstance(item.get("content"), list):
                limited = limited or len(item['content']) > 200
                stack.extend(reversed(item["content"][:200]))
    text = " ".join(chunks)
    return (text[:budget], bool(limited or stack or len(text) > budget)) if with_coverage else text[:budget]


def _jira_references(question, base, projects):
    """Interpret issue/comment selectors without ever using a supplied URL."""
    links = re.findall(r'https?://[^\s<>"\']+', question, re.I)
    plain = question
    approved, comments, rejected = [], [], []
    for raw in links:
        plain = plain.replace(raw, ' ')
        link = raw.rstrip(').,;]')
        try:
            parts = urllib.parse.urlsplit(html.unescape(link))
            match = re.fullmatch(r'/browse/([A-Z][A-Z0-9_]{0,20}-[1-9][0-9]{0,10})/?', parts.path)
            if not match:
                continue
            key = match[1]
            query = urllib.parse.parse_qs(parts.query, keep_blank_values=True, max_num_fields=40)
            focused = query.get('focusedCommentId')
            valid_origin = (parts.scheme == 'https' and parts.hostname == urllib.parse.urlsplit(base).hostname
                            and parts.port in (None, 443) and not parts.username and not parts.password and not parts.fragment)
            valid_key = key.rsplit('-', 1)[0] in projects
            valid_comment = (focused is None or len(focused) == 1
                             and re.fullmatch(r'[1-9][0-9]{0,23}', focused[0]) is not None)
            if not valid_origin or not valid_key or not valid_comment:
                rejected.append({'state': 'unavailable', 'reason': 'invalid_issue_reference'})
                continue
            approved.append(key)
            if focused is not None:
                comments.append((key, focused[0]))
        except ValueError:
            rejected.append({'state': 'unavailable', 'reason': 'invalid_issue_reference'})
    keys = [key for key in dict.fromkeys([*approved, *ISSUE.findall(plain.upper())])
            if key.rsplit('-', 1)[0] in projects]
    exact = list(dict.fromkeys(comments))
    return keys[:3], exact[:3], rejected, len(keys) > 3 or len(exact) > 3


def _jira_relations(data, projects):
    """Expose bounded supplied relationships, never follow their URLs."""
    rows, limited = [], False
    candidates = []
    if data.get('parent') is not None:
        candidates.append(('parent', data['parent']))
    children = data.get('subtasks', [])
    links = data.get('issuelinks', [])
    if not isinstance(children, list) or not isinstance(links, list):
        limited = True
    if isinstance(children, list):
        limited = limited or len(children) > 100
        candidates.extend(('child', row) for row in children[:100])
    if isinstance(links, list):
        limited = limited or len(links) > 100
        for link in links[:100]:
            if not isinstance(link, dict) or not isinstance(link.get('type', {}), dict):
                limited = True
                continue
            for direction in ('inward', 'outward'):
                if direction + 'Issue' in link:
                    relation = _clean(link.get('type', {}).get(direction, link.get('type', {}).get('name', 'related')), 32).replace('\n', ' ')
                    candidates.append((direction + ' ' + relation, link[direction + 'Issue']))
    for label, related in candidates:
        if not isinstance(related, dict):
            limited = True
            continue
        key = related.get('key')
        if not isinstance(key, str) or not ISSUE.fullmatch(key) or key.rsplit('-', 1)[0] not in projects:
            limited = True
            continue
        fields = related.get('fields', {})
        if not isinstance(fields, dict):
            limited = True
            continue
        project = fields.get('project')
        if project is not None and (not isinstance(project, dict) or project.get('key') != key.rsplit('-', 1)[0]):
            limited = True
            continue
        if len(rows) >= 15:
            limited = True
            continue
        status = fields.get('status', {})
        status = _clean(status.get('name', 'unknown') if isinstance(status, dict) else 'unknown', 24).replace('\n', ' ')
        summary = _clean(fields.get('summary', ''), 48).replace('\n', ' ')
        rows.append(_clean(f'{label}: {key}; status: {status}; {summary}', 128))
    components = data.get('components', [])
    if not isinstance(components, list):
        components = []
        limited = True
    limited = limited or len(components) > 5
    names = [_clean(row.get('name', ''), 40).replace('\n', ' ') for row in components[:5] if isinstance(row, dict)]
    text = ('Components: ' + ', '.join(name for name in names if name) + '\n' if names else '')
    if rows:
        text += 'Related issues (supplied metadata; no recursive lookup performed):\n' + '\n'.join(rows) + '\n'
    if limited:
        text += '[Additional relation/component metadata omitted, invalid or outside approved scope.]\n'
    return text, len(rows), limited


def _rank_ticket_history(sources, keys, *, sessions_per_key=3):
    """Most decisive evidence first (owner PRs, saved memory, ticket fields, QA comments, owner commits, sessions),
    interleaved across keys, at most `sessions_per_key` session reports per ticket."""
    def rank(source):
        title = source.title
        if ': linked comment ' in title: return -1
        if source.origin == 'activity' and ' pull request ' in title: return 0
        if ' saved memory ' in title: return 1
        if source.id.startswith('jira-ticket-'): return 2
        if source.id.startswith('jira-comments-'): return 3
        if source.origin == 'activity' and ' commits in ' in title: return 4
        if ' session: ' in title: return 5
        if source.id.startswith('jira-pr-'): return 6
        return 7
    counts, kept = {}, []
    # Session reports oldest first: the ticket's actual work days, not today's mentions of it.
    for source in sorted(sources, key=lambda item: (rank(item), item.title.rsplit(' ', 1)[-1] if ' session: ' in item.title else '')):
        key = next((item for item in keys if source.title.startswith((item + ':', item + ' '))), '')
        if ' session: ' in source.title:
            counts[key] = counts.get(key, 0) + 1
            if counts[key] > sessions_per_key:
                continue
        kept.append((rank(source), keys.index(key) if key in keys else len(keys), source))
    return [source for _, _, source in sorted(kept, key=lambda item: (item[0], item[1]))]


class Knowledge:
    def __init__(self, config, transport=None, *, action_state=None):
        from .work_activity import WorkActivity
        self.activity = WorkActivity(config)
        self.action_state = action_state
        self._local_matches = set()
        self.repositories = list(config.get("repositories", []))
        if len(self.repositories) > 100:
            raise ValueError("At most 100 approved repositories are supported")
        self.atlassian = dict(config.get("atlassian", {}))
        self.transport = transport or _get_json
        from .datadog import Datadog
        self.datadog = Datadog(config.get("datadog"), private_roots=[item["root"] for item in self.repositories])
        from .browser import WorkBrowser
        self.browser = WorkBrowser(config)
        self._status = {"local": {"state": "not_checked"}, "jira": {"state": "not_checked"}, "confluence": {"state": "not_checked"}, "datadog": self.datadog.status()}
        self._requesters = {}
        self._requester_lock = threading.Lock()

    def bind_requester(self, request_id, name, message_url=""):
        """Trusted coordinator identity of who asked; Atlassian writes record it."""
        from .atlassian_actions import Requester
        if not isinstance(request_id, str) or not request_id or not isinstance(name, str) or not name.strip():
            return
        with self._requester_lock:
            if len(self._requesters) >= 64:
                self._requesters.pop(next(iter(self._requesters)))
            self._requesters[request_id] = Requester(name.strip()[:200], message_url if isinstance(message_url, str) else "")

    def release_requester(self, request_id):
        with self._requester_lock:
            self._requesters.pop(request_id, None)

    def requester(self, request_id):
        with self._requester_lock:
            return self._requesters.get(request_id)

    def status(self):
        # Copy prevents a caller from mutating later retrieval status.
        return json.loads(json.dumps(self._status))

    def search_connected(self, question, hints=(), *, issue_keys=()):
        """Search relevant configured connectors, without activity/local routing.

        Explicit linked keys request Jira metadata only. They never establish
        that the owner worked on, completed or released those tickets.
        """
        if not isinstance(question, str) or len(question) > 12000:
            raise ValueError("Question must be bounded text")
        if not isinstance(hints, (tuple, list)) or len(hints) > 8 or any(not isinstance(item, str) or len(item) > 1000 for item in hints):
            raise ValueError("Hints must be bounded query text")
        if not isinstance(issue_keys, (tuple, list)) or len(issue_keys) > 3 or any(not isinstance(key, str) or not ISSUE.fullmatch(key) for key in issue_keys):
            raise ValueError("Linked issue keys must be bounded approved keys")
        combined = (question + "\n" + " ".join(hints))[:12000]
        if contains_sensitive_material(combined):
            raise ValueError("Sensitive source query refused")
        if not issue_keys and re.fullmatch(r'(?:hi|hello|hey|thanks|thank you|good (?:morning|afternoon|evening))[!.\s]*', combined.strip(), re.I):
            for name in ('jira', 'confluence', 'datadog'):
                self._status[name] = {'state': 'not_requested'}
            self._status['connected'] = {'state': 'not_requested', 'reason': 'no_work_topic', 'sources': 0}
            return []
        allowed = {str(project).upper() for project in self.atlassian.get('projects', []) if isinstance(project, str) and KEY.fullmatch(project.upper())}
        keys = list(dict.fromkeys(key for key in issue_keys if key.rsplit('-', 1)[0] in allowed))
        tokens = _tokens(combined)
        from .behavior import is_work_activity_request
        documents_requested = bool(tokens) and (not issue_keys and not is_work_activity_request(question)
            or bool(re.search(r'\b(?:confluence|wiki|docs?|documentation|design|architecture|specification|runbook|mapping)\b', combined, re.I)))
        self._status['jira'] = {'state': 'not_requested'}
        self._status['confluence'] = {'state': 'not_requested'}
        jira, confluence = [], []
        jira_requested = bool(keys) if issue_keys else bool(tokens or ISSUE.search(combined.upper()))
        if (jira_requested or documents_requested) and self.atlassian:
            try:
                base, headers = self._credentials()
            except (ValueError, OSError, UnicodeError):
                for name, requested in (('jira', jira_requested), ('confluence', documents_requested)):
                    if requested:
                        self._status[name] = {'state': 'unavailable', 'reason': 'credential_configuration'}
            else:
                if jira_requested:
                    jira = self._jira(' '.join(keys) if issue_keys else combined, [] if issue_keys else tokens, base, headers)
                if documents_requested:
                    confluence = self._confluence(tokens, base, headers)
        elif not self.atlassian:
            for name, requested in (('jira', jira_requested), ('confluence', documents_requested)):
                if requested:
                    self._status[name] = {'state': 'disabled'}
        jira = [Source(source.id, source.title,
            'Current Jira context; ticket status is not proof of owner work, completion, merge or deployment during the requested work period.\n' + source.text,
            source.url, source.origin) for source in jira]
        # The existing connector itself gates actual remote calls on relevant
        # incident/error intent and enforces its fixed service/environment scope.
        investigation = self.datadog.search(combined, jira_sources=jira) if not issue_keys else []
        self._status['datadog'] = self.datadog.status() if not issue_keys else {'state': 'not_requested'}
        self._status['connected'] = {'state': 'checked', 'bounded': True, 'linked_keys': len(keys),
                                     'sources': len(jira) + len(confluence) + len(investigation)}
        return (jira[:3] + confluence[:3] + investigation[:4])[:MAX_SOURCES]

    def search(self, question, hints=()):
        if not isinstance(question, str) or len(question) > 12000:
            raise ValueError("Question must be bounded text")
        # Hints supply query terms, never filesystem paths, hosts or raw queries.
        if not isinstance(hints, (tuple, list)) or len(hints) > 8 or any(not isinstance(item, str) or len(item) > 1000 for item in hints):
            raise ValueError("Hints must be bounded query text")
        hint_text = " ".join(hints)[:1000]
        remaining = max(0, 12000 - len(question) - 1)
        combined = question + ("\n" + hint_text[:remaining] if hint_text and remaining else "")
        from .behavior import is_work_activity_request
        activity = self.activity.search(question, hints)
        self._status["activity"] = self.activity.status()
        if is_work_activity_request(question):
            # Today's work comes from dated activity, not broad keyword searches
            # that could turn old code or Jira plans into a fabricated standup.
            return activity[:MAX_SOURCES]
        # Classifier terms improve keyword ranking. Original request text stays
        # authoritative for intent, ticket keys and exact trace correlation.
        tokens = _tokens(hint_text + " " + question)
        local = self._local(tokens)
        documents = self.activity.documents(question, hints, exclude=self._local_matches)
        self._status["documents"] = self.activity.document_status
        jira, confluence = [], []
        if self.atlassian:
            try:
                base, headers = self._credentials()
            except (ValueError, OSError, UnicodeError):
                self._status["jira"] = {"state": "unavailable", "reason": "credential_configuration"}
                self._status["confluence"] = {"state": "unavailable", "reason": "credential_configuration"}
            else:
                jira = self._jira(combined, tokens, base, headers)
                confluence = self._confluence(tokens, base, headers)
        else:
            self._status["jira"] = {"state": "disabled"}
            self._status["confluence"] = {"state": "disabled"}
        investigation = self.datadog.search(combined, jira_sources=jira)
        self._status["datadog"] = self.datadog.status()
        # Investigations reserve evidence and an explicit availability source;
        # ordinary questions keep their original local/Jira/Confluence budget.
        selected = (documents + local)[:4] + jira[:2] + confluence[:2] + investigation[:4] if investigation else (documents + local)[:6] + jira[:3] + confluence[:3]
        return (activity + selected)[:MAX_SOURCES]

    def _local(self, tokens):
        candidates, failures = [], 0
        self._local_matches = set()
        total_bytes, files = 0, 0
        def priority(repository):
            names = " ".join([str(repository.get("name", "")), *[str(item)[:80] for item in repository.get("aliases", [])[:10]]])
            return -len(set(tokens).intersection(_tokens(names)))
        for repository in sorted(self.repositories, key=priority):
            try:
                root = Path(repository["root"]).expanduser().absolute()
                if _has_symlink(root) or not root.is_dir():
                    raise ValueError("Unsafe root")
                top = Path(_git(root, "rev-parse", "--show-toplevel", limit=4096).decode().strip()).resolve()
                if top != root.resolve():
                    raise ValueError("Repository root required")
                head = _git(root, "rev-parse", "--verify", "HEAD", limit=256).decode().strip()
                if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
                    raise ValueError("Invalid revision")
                entries = _git(root, "ls-tree", "-rz", "--full-tree", head)
                try:
                    remote = _bitbucket_origin(_git(root, "config", "--local", "--no-includes", "--get", "remote.origin.url", limit=4096).decode())
                except (ValueError, subprocess.SubprocessError):
                    remote = ""
                name = _clean(repository.get("name") or root.name, 80).replace("\n", " ")
                aliases = _tokens(" ".join([name, *[str(item)[:80] for item in repository.get("aliases", [])[:10]]]))
                project_match = bool(set(tokens).intersection(aliases))
                for entry in sorted(entries.split(b"\0")):
                    if files >= MAX_FILES or total_bytes >= MAX_TOTAL:
                        break
                    if not entry:
                        continue
                    metadata, raw_path = entry.split(b"\t", 1)
                    mode, kind, blob_id = metadata.decode("ascii").split()
                    relative = raw_path.decode("utf-8", errors="strict")
                    if mode not in ("100644", "100755") or kind != "blob" or not _eligible(relative):
                        continue
                    file = root.joinpath(*PurePosixPath(relative).parts)
                    if _has_symlink(file) or not file.is_file() or not file.resolve().is_relative_to(root.resolve()):
                        continue
                    if file.stat().st_size > MAX_FILE:
                        continue
                    files += 1
                    data = _read_file(file, root, MAX_FILE)
                    if len(data) > MAX_FILE or b"\0" in data:
                        continue
                    total_bytes += len(data)
                    text = _clean(sanitize_work_code(data.decode("utf-8", errors="strict"), file.suffix.lower()), MAX_FILE)
                    lowered = (relative + "\n" + text).lower()
                    matching = [token for token in tokens if token in lowered]
                    if not matching:
                        continue
                    score = len(matching) + 2 * sum(token in relative.lower() for token in matching) + int(project_match)
                    lines = text.splitlines()
                    index = max(range(len(lines)), key=lambda i: sum(token in lines[i].lower() for token in matching)) if lines else 0
                    start = max(0, index - 3)
                    snippet = "\n".join(f"{i + 1}: {line}" for i, line in enumerate(lines[start:start + 30], start))[:MAX_TEXT]
                    algorithm = hashlib.sha256 if len(blob_id) == 64 else hashlib.sha1
                    unchanged = algorithm(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() == blob_id
                    freshness = "HEAD content" if unchanged else "working-tree content; uncommitted or newline-transformed; no immutable source link"
                    title = f"{name}: {relative} ({head[:12]}, {freshness})"
                    url = remote + "/src/" + head + "/" + urllib.parse.quote(relative, safe="/") + f"#lines-{start + 1}" if remote and unchanged else ""
                    identity = hashlib.sha256((str(root) + relative + head).encode() + data).hexdigest()[:20]
                    content = f"Local repository evidence only; not proof of a remote merge, release or deployment. Revision {head}. {freshness}.\n" + snippet
                    self._local_matches.add(str(file.resolve()))
                    candidates.append((score, relative, Source("local-" + identity, title, content, url, "local")))
            except (OSError, ValueError, UnicodeError, KeyError, subprocess.SubprocessError):
                failures += 1
        candidates.sort(key=lambda item: (-item[0], item[1], item[2].id))
        self._status["local"] = {"state": "degraded" if failures else ("available" if self.repositories else "disabled"), "repositories": len(self.repositories), "failed_repositories": failures, "files_scanned": files, "bounded": files >= MAX_FILES or total_bytes >= MAX_TOTAL}
        return [item[2] for item in candidates[:MAX_SOURCES]]

    def _credentials(self):
        path = Path(self.atlassian.get("env_file", "")).expanduser().absolute()
        if _has_symlink(path) or not path.is_file() or path.stat().st_size > 65536:
            raise ValueError("Private environment file required")
        if any(path.resolve().is_relative_to(Path(item["root"]).expanduser().resolve()) for item in self.repositories):
            raise ValueError("Credentials must remain outside approved repositories")
        from .org_profile import active
        prefixes = active().atlassian_credential_prefixes   # organization.owner.credential_keys.atlassian_prefixes
        keys = {prefix + item for prefix in prefixes for item in ("SITE", "EMAIL", "TOKEN")}
        selected = {}
        for line in _read_file(path, path.parent, 65536).decode("utf-8-sig").splitlines():
            match = re.fullmatch(r"\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*?)\s*", line)
            if match and match[1] in keys:
                selected[match[1]] = match[2].strip("'\"")
        prefix = next((item for item in prefixes if selected.get(item + "EMAIL") and selected.get(item + "TOKEN")), None)
        if not prefix:
            raise ValueError("Credentials incomplete")
        base = _site(self.atlassian.get("base_url") or selected.get(prefix + "SITE"))
        if selected.get(prefix + "SITE") and _site(selected[prefix + "SITE"]) != base:
            raise ValueError("Credential site mismatch")
        email, token = selected[prefix + "EMAIL"], selected[prefix + "TOKEN"]
        if len(email) > 320 or len(token) > 4096 or not email or not token or any(char in email + token for char in "\r\n\0"):
            raise ValueError("Invalid credentials")
        authorization = base64.b64encode((email + ":" + token).encode()).decode()
        return base, {"Authorization": "Basic " + authorization, "Accept": "application/json"}

    def _request(self, base, path, params, headers):
        url = base + path + "?" + urllib.parse.urlencode(params)
        result = self.transport(url, dict(headers), MAX_JSON)
        if not isinstance(result, dict) or len(json.dumps(result).encode()) > MAX_JSON:
            raise ValueError("Invalid or oversized source response")
        return result

    def _jira(self, question, tokens, base, headers):
        projects = [str(item).upper() for item in self.atlassian.get("projects", [])]
        if not projects or any(not KEY.fullmatch(item) for item in projects):
            self._status["jira"] = {"state": "disabled", "reason": "project_allowlist_required"}
            return []
        sources, comment_sources = [], []
        fields = "summary,description,status,updated,project,issuetype,subtasks,issuelinks,parent,components"
        issue_keys, exact_comments, rejected, limited = _jira_references(question, base, projects)
        receipts = {'issues': [], 'comments': list(rejected)}
        failures = len(rejected)
        issues = []
        deadline = time.monotonic() + 30
        if issue_keys:
            for key in issue_keys:
                try:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Jira evidence deadline reached')
                    issue = self._request(base, "/rest/api/3/issue/" + key, {"fields": fields}, headers)
                    if (issue.get('key') != key or not isinstance(issue.get('fields'), dict)
                            or issue['fields'].get('project', {}).get('key') != key.rsplit('-', 1)[0]):
                        raise ValueError('Issue identity mismatch')
                    issues.append(issue)
                except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError):
                    failures += 1
                    receipts['issues'].append({'issue': key, 'state': 'unavailable', 'reason': 'request_failed'})
                    for requested_key, comment_id in exact_comments:
                        if requested_key == key:
                            receipts['comments'].append({'issue': key, 'comment': comment_id,
                                'state': 'unavailable', 'reason': 'issue_unavailable'})
        elif tokens and not rejected:
            try:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Jira evidence deadline reached')
                jql = "project in (" + ",".join(json.dumps(item) for item in projects) + ") AND text ~ " + json.dumps(" ".join(tokens[:8])) + " ORDER BY updated DESC"
                result = self._request(base, "/rest/api/3/search/jql", {"jql": jql, "fields": fields, "maxResults": 6}, headers)
                issues = result.get("issues", [])
                if not isinstance(issues, list) or any(not isinstance(issue, dict) for issue in issues):
                    raise ValueError("Invalid issue list")
            except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError):
                failures += 1
                issues = []
        from .behavior import reply_behavior
        comments_enabled = reply_behavior(self.activity.config)['jira_comments']
        wants_thread = not exact_comments and bool(re.search(r'\b(?:comments?|discussion|discovery|thread|inputs|findings)\b', question, re.I))
        if not comments_enabled and (exact_comments or wants_thread):
            receipts['comments'].append({'state': 'disabled', 'reason': 'disabled_by_owner'})
            limited = True
        for issue in issues[:6]:
            try:
                key = str(issue.get("key", ""))
                data = issue.get("fields", {})
                project = data.get("project", {}).get("key")
                if not ISSUE.fullmatch(key) or key.rsplit("-", 1)[0] not in projects or project != key.rsplit('-', 1)[0]:
                    continue
                relation_text, relation_count, relation_partial = _jira_relations(data, projects)
                limited = limited or relation_partial
                text = ("Status: " + _clean(data.get("status", {}).get("name", "unknown"), 60).replace('\n', ' ')
                        + "; updated: " + _clean(data.get("updated", "unknown"), 80).replace('\n', ' ') + "\n" + relation_text)
                description = _adf(data.get('description'))
                remaining = max(0, MAX_TEXT - len(text) - 65)
                text += description[:remaining] + ('\n[Issue description truncated by evidence budget.]' if len(description) > remaining else '')
                sources.append(Source("jira-" + key, _clean(key + ": " + str(data.get("summary", "")), 180), _clean(text), base + "/browse/" + key, "jira"))
                receipts['issues'].append({'issue': key, 'state': 'available', 'relations': relation_count,
                    'relations_partial': relation_partial})
            except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError):
                failures += 1
                receipts['issues'].append({'state': 'unavailable', 'reason': 'invalid_issue'})
                continue
            for requested_key, comment_id in exact_comments:
                if requested_key != key or not comments_enabled:
                    continue
                try:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Jira evidence deadline reached')
                    comment = self._request(base, '/rest/api/3/issue/' + key + '/comment/' + comment_id, {}, headers)
                    source, partial = self._jira_comment(key, comment, base, expected_id=comment_id)
                    comment_sources.append(source)
                    limited = limited or partial
                    receipts['comments'].append({'issue': key, 'comment': comment_id,
                        'state': 'available', 'partial': partial})
                except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError):
                    failures += 1
                    receipts['comments'].append({'issue': key, 'comment': comment_id,
                        'state': 'unavailable', 'reason': 'request_failed_or_not_permitted'})
            # A topic search may return six issues. Only the three direct issues
            # or first three search matches receive comment-thread lookups.
            if comments_enabled and wants_thread and len(receipts['comments']) < 3:
                source, receipt = self._jira_comment_thread(key, base, headers, deadline=deadline)
                receipts['comments'].append(receipt)
                limited = limited or receipt.get('partial', False)
                if source is not None:
                    comment_sources.append(source)
                if receipt['state'] == 'unavailable':
                    failures += 1
        combined = comment_sources + sources
        self._status['jira'] = {'state': ('degraded' if combined else 'unavailable') if failures else 'available',
            'sources': len(combined), 'bounded': True, 'partial': bool(failures or limited), **receipts}
        if failures:
            self._status['jira']['reason'] = 'some_requested_evidence_unavailable' if combined else 'request_failed'
        # Requested comments take precedence over descriptions in the existing
        # three-Jira-source retrieval budget. Missing comments are never filled
        # with a description presented as if it were the requested comment.
        return combined

    @staticmethod
    def _jira_comment(key, comment, base, *, expected_id=None, body_limit=9000):
        if not isinstance(comment, dict):
            raise ValueError('Invalid comment')
        identifier = comment.get('id')
        if (not isinstance(identifier, str) or not re.fullmatch(r'[1-9][0-9]{0,23}', identifier)
                or expected_id is not None and identifier != expected_id
                or not isinstance(comment.get('body'), (dict, str))):
            raise ValueError('Invalid comment identity or body')
        author = comment.get('author', {})
        author_name = _clean(author.get('displayName', 'unknown') if isinstance(author, dict) else 'unknown', 120).replace('\n', ' ')
        created = _clean(comment.get('created', 'unknown'), 80).replace('\n', ' ')
        updated = _clean(comment.get('updated', 'unknown'), 80).replace('\n', ' ')
        if isinstance(comment['body'], dict) and (comment['body'].get('type') != 'doc' or not isinstance(comment['body'].get('content'), list)):
            raise ValueError('Invalid comment document')
        body, limited = _adf(comment['body'], budget=body_limit + 1, with_coverage=True)
        partial = limited or len(body) > body_limit
        text = (f'Jira comment {identifier} on {key}; author: {author_name}; created: {created}; updated: {updated}.\n'
                'Author statement, not independently verified implementation or test evidence.\n'
                + body[:body_limit] + ('\n[Comment text truncated by evidence budget.]' if partial else ''))
        return Source('jira-comment-' + key + '-' + identifier, key + ': comment ' + identifier,
                      _clean(text, body_limit + 500), base + '/browse/' + key + '?focusedCommentId=' + identifier, 'jira'), partial

    def _jira_comment_thread(self, key, base, headers, *, deadline=None):
        """Read at most three newest-first pages without trusting remote links."""
        entries, seen = [], set()
        offset, total, partial = 0, None, False
        receipt = {'issue': key, 'state': 'available', 'scope': 'recent_comments', 'pages': 0}
        try:
            for _ in range(3):
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError('Jira evidence deadline reached')
                page = self._request(base, '/rest/api/3/issue/' + key + '/comment',
                    {'startAt': offset, 'maxResults': 10, 'orderBy': '-created'}, headers)
                rows, start, count = page.get('comments'), page.get('startAt'), page.get('total')
                if (not isinstance(rows, list) or len(rows) > 10 or type(start) is not int or start != offset
                        or type(count) is not int or count < 0 or count < offset + len(rows)):
                    raise ValueError('Invalid comment page')
                total = count
                receipt['pages'] += 1
                for comment in rows:
                    source, shortened = self._jira_comment(key, comment, base, body_limit=800)
                    if source.id in seen:
                        raise ValueError('Repeated comment page')
                    if sum(len(entry) for entry in entries) + len(source.text) > 10500:
                        partial = True
                        break
                    entries.append(source.text)
                    seen.add(source.id)
                    partial = partial or shortened
                offset += len(rows)
                if len(seen) < offset or offset >= count:
                    break
                if not rows:
                    raise ValueError('Comment pagination did not advance')
            partial = partial or offset < (total or 0)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError):
            receipt.update(state='unavailable', reason='request_failed_or_not_permitted')
            partial = True
        receipt.update(partial=partial, returned=len(seen), total=total)
        if not entries:
            return None, receipt
        completeness = 'Partial recent-comment window; additional or truncated comments remain.' if partial else 'Complete currently visible comment thread.'
        text = f'Jira comments on {key}; newest-created first. Retrieved {len(seen)} of {total if total is not None else "unknown"} visible comments.\n{completeness}\n\n' + '\n\n'.join(entries)
        return Source('jira-comments-' + key, key + ': recent comment thread', _clean(text, 12000), base + '/browse/' + key, 'jira'), receipt

    # ------------------------------------------------------------ ticket-centric owner history

    def ticket_keys(self, question, history=()):
        """Allowed Jira keys in the question, then in recent user turns (at most three)."""
        allowed = {str(project).upper() for project in self.atlassian.get('projects', []) if isinstance(project, str)}
        texts = [question if isinstance(question, str) else '']
        texts += [item.get('content', '') for item in reversed(list(history or ())[-8:]) if isinstance(item, dict) and item.get('role') == 'user']
        keys = []
        for text in texts:
            for key in ISSUE.findall(str(text)[:12000].upper()):
                if (not allowed or key.rsplit('-', 1)[0] in allowed) and key not in keys:
                    keys.append(key)
        return keys[:3]

    def _jira_any(self, base, path, params, headers):
        """GET returning a JSON object or list (field catalog), size-bounded like _request."""
        url = base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        result = (_get_json(url, dict(headers), MAX_JSON, allow_list=True) if self.transport is _get_json
                  else self.transport(url, dict(headers), MAX_JSON))
        if not isinstance(result, (dict, list)) or len(json.dumps(result).encode()) > MAX_JSON:
            raise ValueError('Invalid or oversized source response')
        return result

    def _ticket_fields(self, base, headers):
        """Field ids for 'Developers'/'Team Developers' (discovered once by name); RC-Ready PRs is atlassian.fields.rc_ready_prs."""
        cached = getattr(self, '_developer_fields', None)
        if cached is None:
            try:
                catalog = self._jira_any(base, '/rest/api/3/field', None, headers)
                cached = [item['id'] for item in catalog if isinstance(item, dict) and isinstance(item.get('id'), str)
                          and re.search(r'\bdevelopers?\b', str(item.get('name', '')), re.I)][:3] if isinstance(catalog, list) else []
            except (OSError, ValueError, TypeError, urllib.error.URLError):
                cached = []
            self._developer_fields = cached
        return cached

    @staticmethod
    def _people(value):
        values = value if isinstance(value, list) else [value]
        return ', '.join(_clean(str(item.get('displayName') or ''), 80) for item in values if isinstance(item, dict) and item.get('displayName')) or 'none'

    def ticket_history(self, question, history=(), *, days=60):
        """Owner evidence about the tickets in this conversation, across time (not one requested day).

        Owner sessions, saved memory, the owner's commits and the owner's pull requests are activity-*
        sources; Jira fields, comments (QA reports and discussion) and other people's PRs are jira-*/local-*.
        """
        from .work_activity import ticket_work_history
        keys = self.ticket_keys(question, history)
        status = {'state': 'not_requested', 'keys': keys}
        if not keys:
            self._status['ticket_history'] = status
            return []
        from .native_isolation import _repositories
        roots = []
        for item in self.repositories:
            try:
                roots.append(Path(item['root']).expanduser().absolute())
            except (KeyError, TypeError, ValueError):
                continue
        roots += [root for root in self.activity.collection_roots if isinstance(root, Path)]
        try:
            repositories = [str(path) for path in _repositories([root for root in dict.fromkeys(roots) if root.is_dir()], 64)[0]]
        except (OSError, ValueError):
            repositories = []
        sources, local_status = ticket_work_history(keys, repositories=repositories, days=days)
        status.update(state='checked', local=local_status)
        try:
            base, headers = self._credentials()
        except (ValueError, OSError, UnicodeError):
            status['jira'] = 'unavailable'
            self._status['ticket_history'] = status
            return _rank_ticket_history(sources, keys)
        try:
            owner = str(self._jira_any(base, '/rest/api/3/myself', None, headers).get('displayName') or '').strip().lower()
        except (OSError, ValueError, TypeError, AttributeError, urllib.error.URLError):
            owner = ''
        developers = self._ticket_fields(base, headers)
        from .org_profile import active
        rc_field = [active().jira_field('rc_ready_prs')] if active().jira_field('rc_ready_prs') else []
        status['jira'] = 'checked'
        for key in keys:
            try:
                issue = self._request(base, '/rest/api/3/issue/' + key,
                                      {'fields': ','.join(['summary', 'status', 'assignee', 'updated', *rc_field, *developers])}, headers)
                fields = issue.get('fields', {}) if isinstance(issue.get('fields'), dict) else {}
                rc_ready = _adf(fields.get(rc_field[0]), 1500) if rc_field and fields.get(rc_field[0]) else 'none'
                developer_text = '; '.join(self._people(fields.get(name)) for name in developers if fields.get(name)) or 'none'
                text = (f'Jira {key} "{_clean(str(fields.get("summary") or ""), 300)}": status {_clean(str((fields.get("status") or {}).get("name") or "unknown"), 60)}; '
                        f'assignee {self._people(fields.get("assignee"))}; developers {developer_text}; RC-Ready PRs: {_clean(rc_ready, 1500)}; '
                        f'last updated {str(fields.get("updated") or "")[:10]}. Ticket fields describe the ticket, not who did which work.')
                sources.append(Source('jira-ticket-' + key, key + ': ticket fields', text, base + '/browse/' + key, 'jira'))
                issue_id = issue.get('id')
            except (OSError, ValueError, TypeError, AttributeError, urllib.error.URLError):
                status.setdefault('unavailable', []).append(key)
                continue
            # The exact comments the requester linked (focusedCommentId) are what "did you check this?" is about.
            for comment_id in re.findall(r'browse/' + re.escape(key) + r'\?(?:[^\s#]*&)?focusedCommentId=([1-9][0-9]{0,23})', str(question))[:2]:
                try:
                    comment = self._request(base, '/rest/api/3/issue/' + key + '/comment/' + comment_id, {}, headers)
                    linked, _partial = self._jira_comment(key, comment, base, expected_id=comment_id, body_limit=2500)
                    sources.append(Source(linked.id, f'{key}: linked comment {comment_id} (the one asked about)', linked.text, linked.url, 'jira'))
                except (OSError, ValueError, TypeError, AttributeError, urllib.error.URLError):
                    status.setdefault('linked_comment_unavailable', []).append(comment_id)
            thread, _receipt = self._jira_comment_thread(key, base, headers, deadline=time.monotonic() + 6)
            if thread is not None:
                sources.append(Source(thread.id, key + ': comments (QA reports and discussion)',
                                      'Comments by the people named in each entry (QA reports, reviews, discussion); a comment is not the owner\'s '
                                      'work unless he is its author.\n' + _clean(thread.text, 3000), thread.url, 'jira'))
            if isinstance(issue_id, str) and issue_id.isdigit():
                sources += self._ticket_pull_requests(key, issue_id, base, headers, owner)
        self._status['ticket_history'] = status
        return _rank_ticket_history(sources, keys)

    def _ticket_pull_requests(self, key, issue_id, base, headers, owner):
        """Pull requests Jira's development panel links to the ticket (Bitbucket), owner-authored ones as activity."""
        try:
            value = self._request(base, '/rest/dev-status/latest/issue/detail',
                                  {'issueId': issue_id, 'applicationType': 'bitbucket', 'dataType': 'pullrequest'}, headers)
        except (OSError, ValueError, TypeError, urllib.error.URLError):
            return []
        result = []
        for detail in value.get('detail', [])[:4] if isinstance(value.get('detail'), list) else ():
            for pull in (detail.get('pullRequests') or [])[:20] if isinstance(detail, dict) else ():
                if not isinstance(pull, dict):
                    continue
                number = str(pull.get('id') or '').lstrip('#')
                repository = _clean(str(pull.get('repositoryName') or (pull.get('repository') or {}).get('name') or 'repository'), 80)
                author = _clean(str((pull.get('author') or {}).get('name') or ''), 80)
                state = _clean(str(pull.get('status') or 'unknown'), 20).lower()
                url = str(pull.get('url') or '')
                url = url if re.fullmatch(r'https://bitbucket\.org/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull-requests/\d+', url) else ''
                if not number.isdigit():
                    continue
                owned = bool(owner) and author.strip().lower() == owner
                text = (f'{"Owner" if owned else "Pull request by " + (author or "another author")} pull request {repository} #{number} for {key}: '
                        f'"{_clean(str(pull.get("name") or ""), 200)}". State {state} (last updated {str(pull.get("lastUpdate") or "")[:10]}); '
                        f'{_clean(str((pull.get("source") or {}).get("branch") or ""), 120)} -> {_clean(str((pull.get("destination") or {}).get("branch") or ""), 120)}.')
                identity = hashlib.sha256(('pr' + key + repository + number).encode()).hexdigest()[:20]
                updated = str(pull.get('lastUpdate') or '')[:10]
                title = (f'{key} pull request {repository} #{number} ({state}): reported work {updated}'
                         if owned and re.fullmatch(r'\d{4}-\d{2}-\d{2}', updated) else f'{key}: pull request {repository} #{number} ({state})')
                result.append(Source(('activity-' if owned else 'jira-pr-') + identity, title,
                                     text, url, 'activity' if owned else 'jira'))
        return result

    def _confluence(self, tokens, base, headers):
        spaces = [str(item) for item in self.atlassian.get("spaces", [])]
        if not spaces or any(not SPACE_KEY.fullmatch(item) for item in spaces):
            self._status["confluence"] = {"state": "disabled", "reason": "space_allowlist_required"}
            return []
        sources = []
        try:
            if tokens:
                cql = "type=page AND space in (" + ",".join(json.dumps(item) for item in spaces) + ") AND text ~ " + json.dumps(" ".join(tokens[:8]))
                result = self._request(base, "/wiki/rest/api/search", {"cql": cql, "limit": 6, "expand": "content.space,content.version,content.body.view"}, headers)
                rows = result.get("results", [])
                if not isinstance(rows, list):
                    raise ValueError("Invalid page list")
            else:
                rows = []
            for row in rows[:6]:
                content = row.get("content", {})
                identifier = str(content.get("id", ""))
                space = content.get("space", {}).get("key") or row.get("space", {}).get("key")
                if not re.fullmatch(r"[0-9]{1,24}", identifier) or space not in spaces:
                    continue
                body = content.get("body", {}).get("view", {}).get("value")
                excerpt = html.unescape(re.sub(r"<[^>]{0,1000}>", " ", str(body if isinstance(body, str) else row.get("excerpt", ""))))
                version = content.get("version", {}).get("number", "unknown")
                title = _clean(content.get("title", row.get("title", "")), 180)
                # Generate URLs from validated IDs; never trust result links or
                # next-page URLs, which can point outside the approved origin.
                url = base + "/wiki/spaces/" + urllib.parse.quote(space, safe="") + "/pages/" + identifier
                completeness = "bounded page content" if isinstance(body, str) else "search excerpt; full page not retrieved"
                sources.append(Source("confluence-" + identifier, title, _clean(f"Confluence {completeness}; version {version}.\n{excerpt}"), url, "confluence"))
            self._status["confluence"] = {"state": "available", "sources": len(sources), "bounded": True}
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError):
            self._status["confluence"] = {"state": "unavailable", "reason": "request_failed"}
        return sources
