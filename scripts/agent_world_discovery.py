"""Read-only local AI process/session discovery. Never invokes a provider runtime."""
from copy import deepcopy
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import threading
import time

_providers_spec = importlib.util.spec_from_file_location("_agent_world_providers", Path(__file__).with_name("agent_world_providers.py"))
providers = importlib.util.module_from_spec(_providers_spec)
_providers_spec.loader.exec_module(providers)
activity_rules = providers.activity

PROVIDERS = {
    "Codex": {"names": {"codex", "codex-cli"}, "packages": ("/@openai/codex/", "/openai.chatgpt-")},
    "Claude Code": {"names": {"claude"}, "packages": ("/@anthropic-ai/claude-code/", "/anthropic.claude-code-")},
    "Gemini CLI": {"names": {"gemini"}, "packages": ("/@google/gemini-cli/",)},
    "OpenCode": {"names": {"opencode"}, "packages": ("/opencode-ai/",)},
    "Aider": {"names": {"aider"}, "packages": ("/aider-chat/",)},
    "Ollama": {"names": {"ollama"}, "packages": ()},
    "LM Studio": {"names": {"lm studio", "lm-studio", "lmstudio", "eng"}, "packages": ()},
    "Cursor": {"names": {"cursor"}, "packages": ()},
    "Windsurf": {"names": {"windsurf"}, "packages": ()},
    "GitHub Copilot": {"names": {"copilot"}, "packages": ("/@github/copilot/",)},
    "Amazon Q": {"names": {"q", "q-chat"}, "packages": ("/@aws/amazon-q/",)},
    "Kiro": {"names": {"kiro", "kiro-cli"}, "packages": ()},
}
PROCESS_LIMIT = 3000
FILE_LIMIT = 2000
RECORD_LIMIT = 200
ROLES = ("planner", "designer", "builder", "reviewer", "qa", "security")
CLAUDE_SPECIALISTS = {"frank-planner": "planner", "frank-designer": "designer",
                      "frank-coder": "builder", "frank-reviewer": "reviewer",
                      "frank-qa": "qa", "frank-security": "security",
                      "correctness": "reviewer", "ui_design": "designer",
                      "Explore": "planner", "Plan": "planner"}
CODEX_AGENT_ROLES = {"correctness": "reviewer", "review": "reviewer", "ui_design": "designer",
                     "design": "designer", "planning": "planner", "plan": "planner",
                     "build": "builder", "coding": "builder", "test": "qa", "testing": "qa",
                     "security": "security", "qa": "qa"}
UUID = re.compile(r"[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}\Z")


def timestamp(value=None):
    return datetime.fromtimestamp(time.time() if value is None else value, timezone.utc).isoformat()


def basename(value):
    return value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def workspace_label(value):
    return providers.workspace_identity(value)["workspace"]


def opaque(provider, identity):
    return hashlib.sha256((provider + ":" + identity).encode()).hexdigest()[:32]


def codex_agent_role(agent_path):
    """Classify only an exact, provider-owned agent path segment."""
    if not isinstance(agent_path, str) or len(agent_path) > 256 or not agent_path.startswith("/root/"):
        return None
    segment = agent_path.rsplit("/", 1)[-1]
    return segment if segment in ROLES else CODEX_AGENT_ROLES.get(segment)


def provider_label(value):
    aliases = {"claude": "Claude Code", "gemini": "Gemini CLI", "copilot": "GitHub Copilot", "q": "Amazon Q"}
    known = {key.lower(): key for key in PROVIDERS}
    return aliases.get(value.lower(), known.get(value.lower(), value))


def process_rule(value):
    provider, separator, executable = value.partition("=")
    if (not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", provider)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", executable)):
        raise ValueError("Provider process rule must be Provider=executable-name")
    return provider_label(provider), executable.lower().removesuffix(".exe")


def argv_tokens(command):
    # Used only for entrypoint recognition and opaque resume IDs, never displayed.
    if isinstance(command, list):
        return [v[:2048] for v in command[:100] if isinstance(v, str)]
    if isinstance(command, str):
        return [a or b for a, b in re.findall(r'"([^"\r\n]*)"|([^\s"\r\n]+)', command[:4096])][:100]
    return []


def recognize(process, custom=()):
    name = basename(process.get("name", "")).lower().removesuffix(".exe")
    tokens = argv_tokens(process.get("args"))
    for provider, executable in custom:
        if name == executable:
            return provider, tokens
    for provider, definition in PROVIDERS.items():
        if name in definition["names"]:
            return provider, tokens
    if name not in ("node", "nodejs", "python", "python3", "pythonw", "bun", "deno") and not re.fullmatch(r"python3\.\d+", name):
        return None, []
    # A provider mentioned in a prompt or shell command is not a CLI entrypoint.
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        if tokens[index] in ("-e", "--eval", "-p", "--print", "-c"):
            return None, []
        if tokens[index] == "-m":
            return ("Aider", tokens) if index + 1 < len(tokens) and tokens[index + 1] in ("aider", "aider.main") else (None, [])
        index += 2 if tokens[index] in ("-r", "--require", "--import", "--loader") else 1
    entry = tokens[index].replace("\\", "/").lower() if index < len(tokens) else ""
    for provider, definition in PROVIDERS.items():
        if any(package in entry for package in definition["packages"]):
            return provider, tokens
    return None, []


def session_argument(tokens):
    for index, token in enumerate(tokens):
        candidate = None
        if token in ("--session-id", "--resume", "resume") and index + 1 < len(tokens):
            candidate = tokens[index + 1]
        elif token.startswith(("--session-id=", "--resume=")):
            candidate = token.split("=", 1)[1]
        if isinstance(candidate, str) and UUID.fullmatch(candidate):
            return candidate.lower()
    return None


def collect_processes():
    """OS-owned metadata only. Raw arguments never leave the collector pipeline."""
    if os.name == "nt":
        executable = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = """[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new();
$all = @(Get-CimInstance Win32_Process -ErrorAction Stop);
$items = @($all | Select-Object -First 3000 | ForEach-Object {
  $cmd = [string]$_.CommandLine; $exe = [string]$_.Name;
  [pscustomobject]@{pid=[int]$_.ProcessId;parent=[int]$_.ParentProcessId;
    name=$exe.Substring(0,[Math]::Min(80,$exe.Length));
    args=$cmd.Substring(0,[Math]::Min(4096,$cmd.Length))}
});
@{items=$items;partial=($all.Count -gt 3000)} | ConvertTo-Json -Compress -Depth 4"""
        result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode or len(result.stdout) > 32 * 1024 * 1024:
            raise OSError("Process collector unavailable")
        data = json.loads(result.stdout.decode("utf-8-sig"))
        return data["items"], data["partial"]
    if sys.platform.startswith("linux"):
        rows, partial = [], False
        pids = sorted((p for p in Path("/proc").iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
        partial = len(pids) > PROCESS_LIMIT
        for path in pids[:PROCESS_LIMIT]:
            try:
                with (path / "cmdline").open("rb") as stream:
                    raw = stream.read(4097)
                tokens = raw[:4096].decode("utf-8", errors="replace").split("\0")
                if not tokens[0]:
                    continue
                status = (path / "status").read_text()
                parent = re.search(r"^PPid:\s*(\d+)", status, re.M)
                rows.append({"pid": int(path.name), "parent": int(parent[1]) if parent else 0,
                             "name": basename(tokens[0]), "args": tokens})
            except PermissionError:
                partial = True
            except (OSError, ValueError):
                continue  # A process may end during enumeration.
        return rows, partial
    if sys.platform == "darwin":
        result = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,comm="], capture_output=True, timeout=8)
        if result.returncode or len(result.stdout) > 2 * 1024 * 1024:
            raise OSError("Process collector unavailable")
        rows = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()[:PROCESS_LIMIT]:
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                rows.append({"pid": int(parts[0]), "parent": int(parts[1]), "name": basename(parts[2]), "args": []})
        return rows, True  # Entry-point arguments aren't available in this lane.
    raise OSError("Process collector unsupported")


def safe_path(path, root):
    if any(p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()) for p in (path, *path.parents)):
        return False
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


ACTIVITY_TTL = 300
ACTIVITY_FILES = 24
ACTIVITY_BYTES = 262144
TRANSCRIPT_BYTES = 524288
TRANSCRIPT_TEXT = 4000


def session_transcript(record, root, now=None):
    """Read a bounded, exact-session transcript tail for an explicitly selected worker."""
    now = time.time() if now is None else now
    path = record["path"]
    if record["provider"] not in ("Codex", "Claude Code") or not safe_path(path, root):
        return {"available": False, "reason": "This provider has no readable local transcript."}
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Not a regular transcript")
            if now - info.st_mtime > 300:
                return {"available": False, "reason": "This provider has not written current session text to its local transcript."}
            offset = max(0, info.st_size - TRANSCRIPT_BYTES)
            stream.seek(offset)
            raw = stream.read(TRANSCRIPT_BYTES)
        if offset:
            raw = raw.partition(b"\n")[2]
        rows = raw.split(b"\n")[:-1]  # Ignore a line still being written.
        entries = []
        def add(at, speaker, body):
            if not isinstance(body, str) or not body.strip():
                return
            entries.append({"at": at, "speaker": speaker, "text": body[:TRANSCRIPT_TEXT]})
            del entries[:-80]
        for line in rows[-512:]:
            if len(line) > 131072:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            at = row.get("timestamp")
            if not isinstance(at, str) or len(at) > 40:
                continue
            try:
                datetime.fromisoformat(at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if record["provider"] == "Claude Code":
                identity = row.get("sessionId")
                if not isinstance(identity, str) or identity.lower() != record["session"]:
                    continue
                message = row.get("message")
                if not isinstance(message, dict) or row.get("type") not in ("assistant", "user"):
                    continue
                speaker = "Assistant" if row["type"] == "assistant" else "You"
                blocks = message.get("content")
                if isinstance(blocks, str):
                    add(at, speaker, blocks)
                elif isinstance(blocks, list):
                    for block in blocks[:24]:
                        if not isinstance(block, dict):
                            continue
                        kind = block.get("type")
                        if kind == "text":
                            add(at, speaker, block.get("text"))
                        elif kind == "tool_use":
                            name = block.get("name")
                            if isinstance(name, str) and len(name) <= 80:
                                detail = block.get("input")
                                add(at, "Tool call", name + "\n" + json.dumps(detail, ensure_ascii=False, default=str)[:TRANSCRIPT_TEXT])
                        elif kind == "tool_result":
                            value = block.get("content")
                            add(at, "Tool result", value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))
            else:
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("type")
                if row.get("type") == "event_msg" and kind == "user_message":
                    add(at, "You", payload.get("message"))
                elif row.get("type") == "response_item":
                    if kind == "message" and payload.get("role") == "assistant":
                        for block in (payload.get("content") or [])[:24]:
                            if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                                add(at, "Assistant", block.get("text"))
                    elif kind in ("function_call", "custom_tool_call"):
                        name = payload.get("name") or payload.get("namespace")
                        detail = payload.get("arguments") or payload.get("input")
                        if isinstance(name, str) and len(name) <= 80:
                            add(at, "Tool call", name + "\n" + (detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, default=str)))
                    elif kind in ("function_call_output", "custom_tool_call_output"):
                        add(at, "Tool result", payload.get("output"))
        return {"available": True, "live": 0 <= now - info.st_mtime <= 30,
                "updatedAt": timestamp(info.st_mtime), "entries": entries}
    except (OSError, ValueError, TypeError, RecursionError):
        return {"available": False, "reason": "The local transcript cannot be read."}
HUMAN_INPUT_TOOLS = {"AskUserQuestion", "request_user_input", "request_user_input_async"}
QUESTION_TEXT = 8000
ANSWER_TEXT = 4000


class ConferenceError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def bounded_text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
            and not any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 for c in value))


def validate_question(value):
    if (not isinstance(value, dict) or not {"id", "text"} <= set(value) or set(value) - {"id", "text", "choices"}
            or not isinstance(value["id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", value["id"])
            or not bounded_text(value["text"], QUESTION_TEXT)
            or not isinstance(value.get("choices", []), list) or len(value.get("choices", [])) > 12
            or any(not bounded_text(choice, 200) for choice in value.get("choices", []))):
        raise ValueError("Invalid bounded question")
    return {"id": value["id"], "text": value["text"], "choices": deepcopy(value.get("choices", []))}


def written_question(blocks):
    if isinstance(blocks, str):
        text = blocks
    elif isinstance(blocks, list):
        text = "\n".join(block["text"] for block in blocks[:24] if isinstance(block, dict)
                         and block.get("type") in ("text", "output_text") and isinstance(block.get("text"), str))
    else:
        return None
    return text if bounded_text(text, QUESTION_TEXT) and text.strip().endswith("?") else None


def structured_question(value):
    """Read only exact question/choice fields, never invent a prompt from tool metadata."""
    if isinstance(value, str):
        if len(value) > 32768:
            return None
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    questions = value.get("questions") if isinstance(value, dict) else None
    if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
        return None
    texts, choices = [], []
    for question in questions:
        if not isinstance(question, dict) or not bounded_text(question.get("question"), QUESTION_TEXT):
            return None
        texts.append(question["question"])
        options = question.get("options", [])
        if not isinstance(options, list) or len(options) > 12:
            return None
        for option in options:
            choice = option.get("label") if isinstance(option, dict) else option
            if not bounded_text(choice, 200):
                return None
            choices.append(choice)
    text = "\n\n".join(texts)
    if not bounded_text(text, QUESTION_TEXT) or len(choices) > 12:
        return None
    return {"text": text, "choices": choices if len(questions) == 1 else []}


def session_question(record, root):
    """Selected private read; older text is allowed only after the caller confirms a live wait."""
    path, provider = record["path"], record["provider"]
    if provider not in ("Codex", "Claude Code") or not safe_path(path, root):
        return None
    if provider == "Claude Code" and not record.get("child") and path.stem.lower() != record["key"]:
        return None
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            offset = max(0, info.st_size - TRANSCRIPT_BYTES)
            stream.seek(offset)
            raw = stream.read(TRANSCRIPT_BYTES)
        if offset:
            raw = raw.partition(b"\n")[2]
        if not raw.endswith(b"\n"):
            return None
        pending, candidate, mode, call = None, None, None, None
        for line in raw.splitlines()[-512:]:
            if len(line) > 131072:
                return None
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            at = row.get("timestamp")
            if not isinstance(at, str) or len(at) > 40:
                continue
            parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.timestamp() > time.time() + 1:
                continue
            if provider == "Claude Code":
                if row.get("sessionId", "").lower() != record.get("session", record["key"]):
                    continue
                message = row.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if row.get("type") == "user":
                    results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
                    if not results or mode == "claude" and any(b.get("tool_use_id") == call for b in results):
                        pending = candidate = None
                    continue
                if row.get("type") != "assistant":
                    continue
                tools = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"] if isinstance(content, list) else []
                for tool in tools:
                    if tool.get("name") in HUMAN_INPUT_TOOLS:
                        detail = structured_question(tool.get("input"))
                        call, mode = tool.get("id"), "claude"
                        pending = {**detail, "source": [at, call]} if detail else None
                if message.get("stop_reason") == "end_turn":
                    text = written_question(content)
                    pending = {"text": text, "choices": [], "source": [at, "text"]} if text else None
                elif tools and not any(b.get("name") in HUMAN_INPUT_TOOLS for b in tools):
                    pending = None
            else:
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("type")
                if (row.get("type") == "event_msg" and kind in ("user_message", "turn_aborted")
                        or row.get("type") == "response_item" and kind == "message" and payload.get("role") == "user"):
                    pending = candidate = None
                elif row.get("type") == "response_item" and kind in ("function_call_output", "custom_tool_call_output"):
                    if mode == "sync" and payload.get("call_id") == call:
                        pending = None
                elif row.get("type") == "response_item" and kind == "message" and payload.get("role") == "assistant":
                    text = written_question(payload.get("content"))
                    candidate = {"text": text, "choices": [], "source": [at, "text"]} if text else None
                elif row.get("type") == "event_msg" and kind == "task_complete":
                    if candidate:
                        pending = candidate
                    candidate = None
                elif row.get("type") == "response_item" and kind in ("function_call", "custom_tool_call"):
                    candidate = None
                    name = payload.get("name")
                    if name in HUMAN_INPUT_TOOLS:
                        detail = structured_question(payload.get("arguments", payload.get("input")))
                        call, mode = payload.get("call_id"), "async" if name == "request_user_input_async" else "sync"
                        pending = {**detail, "source": [at, call]} if detail else None
                    else:
                        pending = None
        return pending
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return None


def final_question(blocks):
    """Recognize an assistant's final written question without retaining its text."""
    if isinstance(blocks, str):
        return blocks.strip().endswith("?")
    if isinstance(blocks, list):
        text = [block.get("text") for block in blocks if isinstance(block, dict)
                and block.get("type") in ("text", "output_text") and isinstance(block.get("text"), str)]
        return bool(text and text[-1].strip().endswith("?"))
    return False


def tool_activity(record, root, now, previous_activity=None):
    """Classify bounded current operations locally; export fixed metadata only."""
    if record["provider"] not in ("Codex", "Claude Code"):
        return None
    path = record["path"]
    if not safe_path(path, root):
        return None
    # Root sessions and nested agents have different identities and file layouts.
    if record["provider"] == "Claude Code" and not record.get("child") and path.stem.lower() != record["key"]:
        return None
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 <= now - info.st_mtime <= ACTIVITY_TTL:
                return None
            offset = max(0, info.st_size - ACTIVITY_BYTES)
            stream.seek(offset)
            raw = stream.read(ACTIVITY_BYTES)
        if offset:
            raw = raw.partition(b"\n")[2]
        if not raw.endswith(b"\n"):
            return None  # A partially written event cannot establish activity.
        lines = raw.splitlines()
        if len(lines) > 256 or any(len(line) > 65536 for line in lines):
            return None
        question_pending = bool(previous_activity and previous_activity.get("awaitingHuman"))
        role = previous_activity.get("role") if question_pending else None
        current_intent = None
        terminal_calls, terminal_roles = {}, {}
        action = label = None
        question_mode = previous_activity.get("awaitingHumanMode") if question_pending else None
        question_call = previous_activity.get("_questionCall") if question_pending else None
        plain_question_candidate = False
        answer_return = False
        busy, started = False, False
        event_at = datetime.fromisoformat(previous_activity["updatedAt"]) if question_pending else None
        recent_events = [event for event in previous_activity.get("recentEvents", [])
                         if 0 <= now - datetime.fromisoformat(event["at"]).timestamp() <= ACTIVITY_TTL] if question_pending else []
        def add_event(at, text):
            recent_events.append({"at": at.isoformat(), "label": text})
            del recent_events[:-8]
        for line in lines:
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            when = row.get("timestamp")
            if not isinstance(when, str) or len(when) > 40:
                continue
            at = datetime.fromisoformat(when.replace("Z", "+00:00"))
            if at.tzinfo is None or not 0 <= now - at.timestamp() <= ACTIVITY_TTL:
                continue
            if record["provider"] == "Claude Code":
                session_identity = row.get("sessionId")
                if not isinstance(session_identity, str) or not UUID.fullmatch(session_identity) or session_identity.lower() != record.get("session", record["key"]):
                    continue
                message = row.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if row.get("type") == "user":
                    results = [c for c in content if isinstance(c, dict) and c.get("type") == "tool_result"] if isinstance(content, list) else []
                    tool_result = bool(results)
                    answered = question_pending and (not tool_result or question_mode == "claude" and any(c.get("tool_use_id") == question_call for c in results))
                    if answered:
                        question_pending = False
                        question_mode = question_call = None
                        answer_return = True
                        event_at = at
                        add_event(at, "Answer received")
                    plain_question_candidate = False
                    if not tool_result:
                        answer_return = answered
                        busy, started = False, True
                        if not answer_return:
                            role = None
                        current_intent = None
                        action = label = None
                        add_event(at, "New turn")
                    continue
                if row.get("type") != "assistant":
                    continue
                if message.get("stop_reason") in ("end_turn", "max_tokens", "stop_sequence", "refusal"):
                    busy = False
                    event_at = at
                    if message.get("stop_reason") == "end_turn" and final_question(content):
                        question_pending, question_mode = True, "text"
                        add_event(at, "Awaiting your answer")
                    else:
                        add_event(at, "Turn finished")
                    continue
                calls = [(c.get("name"), c.get("input")) for c in content if isinstance(c, dict) and c.get("type") == "tool_use"] if isinstance(content, list) else []
                names = [name for name, _ in calls]
                if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "text" for c in content):
                    current_intent = activity_rules.assistant_intent(content)
                if any(name in HUMAN_INPUT_TOOLS for name in names):
                    question_pending, busy = True, False
                    question_mode = "claude"
                    question_call = next((c.get("id") for c in content if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") in HUMAN_INPUT_TOOLS), None)
                    action = label = None
                    event_at = at
                    add_event(at, "Awaiting your answer")
                    continue
                busy = True
                event_at = at
                if not names:
                    projected = activity_rules.classify("assistant_work", intent=current_intent)
                    role, action, label = projected["role"], projected["action"], projected["label"]
                    add_event(at, label or "Assistant responding")
            else:
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                if row.get("type") == "event_msg" and payload.get("type") == "task_started":
                    plain_question_candidate = False
                    started, busy = True, True
                    current_intent = None
                    if not question_pending and not answer_return:
                        role = None
                    action = label = None
                    event_at = at
                    add_event(at, "Turn started")
                    continue
                if row.get("type") == "event_msg" and payload.get("type") in ("task_complete", "turn_aborted"):
                    if payload.get("type") == "turn_aborted":
                        question_pending = False
                        question_mode = question_call = None
                    busy, started = False, False
                    event_at = at
                    if payload.get("type") == "task_complete" and plain_question_candidate:
                        question_pending, question_mode = True, "text"
                        add_event(at, "Awaiting your answer")
                    else:
                        add_event(at, "Turn interrupted" if payload.get("type") == "turn_aborted" else "Turn finished")
                    plain_question_candidate = False
                    continue
                if (row.get("type") == "event_msg" and payload.get("type") == "user_message"
                        or row.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "user"):
                    answer_return = question_pending
                    question_pending = False
                    question_mode = question_call = None
                    plain_question_candidate = False
                    started, busy = True, False
                    current_intent = None
                    if not answer_return:
                        role = None
                    action = label = None
                    event_at = at
                    add_event(at, "New turn")
                    continue
                if row.get("type") == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
                    call = payload.get("call_id")
                    if isinstance(call, str):
                        command_role = terminal_calls.pop(call, None)
                        handle = activity_rules.terminal_session(payload.get("output"))
                        if command_role and handle is not None and len(terminal_roles) < 32:
                            terminal_roles[handle] = command_role
                if row.get("type") == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output") and question_pending:
                    # Synchronous input returns its answer as a tool result. Async
                    # requests acknowledge immediately and remain pending.
                    if question_mode == "sync" and payload.get("call_id") == question_call:
                        question_pending = False
                        question_mode = question_call = None
                        answer_return = True
                        event_at = at
                        add_event(at, "Answer received")
                    continue
                if row.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "assistant":
                    plain_question_candidate = final_question(payload.get("content"))
                    current_intent = activity_rules.assistant_intent(payload.get("content"))
                    if current_intent and started:
                        projected = activity_rules.classify("assistant_work", intent=current_intent)
                        role, action, label = projected["role"], projected["action"], projected["label"]
                        event_at, busy = at, True
                        add_event(at, label)
                    continue
                if row.get("type") != "response_item" or payload.get("type") not in ("function_call", "custom_tool_call"):
                    continue
                plain_question_candidate = False
                namespace = payload.get("namespace")
                raw_name = payload.get("name")
                names = [namespace + "." + raw_name if isinstance(raw_name, str)
                         and namespace in ("functions", "collaboration") else raw_name]
                calls = [(names[0], payload.get("arguments", payload.get("input")))]
                if raw_name in HUMAN_INPUT_TOOLS:
                    question_pending, busy = True, False
                    question_mode = "async" if raw_name == "request_user_input_async" else "sync"
                    question_call = payload.get("call_id")
                    action = label = None
                    event_at = at
                    add_event(at, "Awaiting your answer")
                    continue
                if not started:
                    continue
                busy = True
            for name, inputs in calls:
                if not isinstance(name, str):
                    continue
                handle = activity_rules.polled_session(name, inputs)
                running_role = terminal_roles.get(handle) if handle is not None else None
                projected = activity_rules.classify(name, inputs, intent=activity_rules.ROLE_LABELS[running_role] if running_role else current_intent,
                                                     declared_role=record.get("specialistRole"))
                role, action, label = projected["role"], projected["action"], projected["label"]
                if record["provider"] == "Codex" and role and isinstance(payload.get("call_id"), str) and len(payload["call_id"]) <= 200 and len(terminal_calls) < 32 and name in ("exec_command", "functions.exec_command", "functions.exec", "exec"):
                    terminal_calls[payload["call_id"]] = role
                event_at = at
                add_event(at, label or "Using tool")
        if question_pending and event_at:
            return {"status": "event-waiting", "role": role, "action": None, "awaitingHuman": True,
                    "awaitingHumanMode": question_mode,
                    "_questionCall": question_call,
                    "taskLabel": None, "taskRef": None, "updatedAt": event_at.isoformat(),
                    "recentEvents": recent_events,
                    "evidence": "Local human-input request observed; awaiting a reply"}
        lifecycle_wait = bool(recent_events and recent_events[-1]["label"] in ("Turn finished", "Turn interrupted") and not busy)
        if event_at and (role or lifecycle_wait):
            return {"status": "event-working" if busy else "event-waiting", "role": role,
                    "action": action if busy else None, "taskLabel": label,
                    "taskRef": opaque("activity", record["provider"] + ":" + record["key"]) if role else None,
                    "updatedAt": event_at.isoformat(),
                    "recentEvents": recent_events,
                    "evidence": "Local tool events; department follows activity, not an assigned specialist role"}
        if busy and event_at and now - event_at.timestamp() <= 30:
            return {"status": "event-working", "role": None, "action": None,
                    "taskLabel": None, "taskRef": None, "updatedAt": event_at.isoformat(),
                    "recentEvents": recent_events,
                    "evidence": "Local assistant activity observed; task details unavailable"}
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    return None


def claude_subagent_roles(records, root, now):
    """Match a child ID to its parent's explicit Agent call; keep only the role."""
    children = [record for record in records if record.get("child") and 0 <= now - record["modified"] <= ACTIVITY_TTL]
    parents = {}
    for child in children:
        parent = child["path"].parent.parent.parent / (child["session"] + ".jsonl")
        if safe_path(parent, root):
            parents.setdefault(parent, []).append(child)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    for path, group in parents.items():
        try:
            with os.fdopen(os.open(path, flags), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    continue
                offset = max(0, info.st_size - 2 * 1024 * 1024)
                stream.seek(offset)
                raw = stream.read(2 * 1024 * 1024)
            if offset:
                raw = raw.partition(b"\n")[2]
            calls, matches = {}, {}
            for line in raw.splitlines()[-512:]:
                if len(line) > 65536:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("sessionId"), str) or row["sessionId"].lower() != group[0]["session"]:
                    continue
                message = row.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if not isinstance(content, list):
                    continue
                for block in content[:24]:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use" and block.get("name") in ("Agent", "Task"):
                        tool_input = block.get("input")
                        specialist = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
                        role = specialist if isinstance(specialist, str) and specialist in ROLES else CLAUDE_SPECIALISTS.get(specialist) if isinstance(specialist, str) else None
                        if role and isinstance(block.get("id"), str):
                            calls[block["id"]] = role
                    elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                        for part in block.get("content", [])[:8] if isinstance(block.get("content"), list) else []:
                            if isinstance(part, dict) and isinstance(part.get("text"), str) and len(part["text"]) <= 8192:
                                for agent in re.findall(r"(?m)^\s*agentId:\s*([A-Za-z0-9_-]{1,64})\b", part["text"]):
                                    matches[agent.lower()] = calls[block["tool_use_id"]]
            for child in group:
                role = matches.get(child["path"].stem.removeprefix("agent-").lower())
                if role:
                    child["specialistRole"] = role
        except (OSError, ValueError, TypeError, RecursionError):
            continue


def session_records(provider, root):
    """Bounded metadata projection; no titles, messages, prompts or tool bodies."""
    root = Path(root).absolute()
    if not root.exists():
        return [], "not-found", False
    if not safe_path(root, root) or not root.is_dir():
        return [], "unavailable", True
    candidates, visited, partial = [], 0, False
    errors = []
    for directory, children, files in os.walk(root, followlinks=False, onerror=lambda _: errors.append(True)):
        visited += 1
        if visited > FILE_LIMIT:
            partial = True
            break
        allowed_children = [name for name in children if safe_path(Path(directory) / name, root)]
        partial = partial or len(allowed_children) != len(children)
        children[:] = allowed_children
        for name in files:
            visited += 1
            if visited > FILE_LIMIT:
                partial = True
                break
            if not name.endswith(".jsonl"):
                continue
            path = Path(directory) / name
            try:
                if safe_path(path, root):
                    info = path.stat()
                    if stat.S_ISREG(info.st_mode):
                        candidates.append((info.st_mtime, path))
                    else:
                        partial = True
                else:
                    partial = True
            except OSError:
                partial = True
        if visited > FILE_LIMIT:
            break
    if len(candidates) > RECORD_LIMIT:
        partial = True
    records = []
    for modified, path in sorted(candidates, key=lambda pair: pair[0], reverse=True)[:RECORD_LIMIT]:
        try:
            identity, workspace = None, providers.workspace_identity(None)
            specialist_role = None
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Session metadata must be a regular file")
                for _ in range(8):
                    raw = stream.readline(65537)
                    if not raw:
                        break
                    if len(raw) > 65536:
                        partial = True
                        break
                    row = json.loads(raw)
                    if not isinstance(row, dict):
                        continue
                    if provider == "Codex":
                        payload = row.get("payload")
                        if row.get("type") != "session_meta" or not isinstance(payload, dict):
                            continue
                        candidate = payload.get("id") or payload.get("session_id")
                        workspace = providers.workspace_identity(payload.get("cwd"))
                        explicit_role = payload.get("agent_role")
                        if isinstance(explicit_role, str) and explicit_role in ROLES:
                            specialist_role = explicit_role
                    elif provider == "Claude Code":
                        candidate = row.get("sessionId")
                        if workspace["workspaceId"] is None:
                            workspace = providers.workspace_identity(row.get("cwd"))
                    elif provider == "Gemini CLI":
                        if path.parent.name != "chats" or path.parent.parent.parent != root or not path.name.startswith("session-"):
                            break
                        candidate = row.get("sessionId")
                    else:
                        break
                    if isinstance(candidate, str) and UUID.fullmatch(candidate):
                        identity = candidate.lower()
                    if identity and (provider in ("Codex", "Gemini CLI") or workspace["workspaceId"] is not None):
                        break
            if identity:
                child = False
                if provider == "Claude Code" and path.parent.name == "subagents":
                    parent = path.parent.parent.name
                    if not UUID.fullmatch(parent) or parent.lower() != identity or not re.fullmatch(r"agent-[A-Za-z0-9_-]{1,64}", path.stem):
                        continue
                    child = True
                elif provider == "Claude Code" and "subagents" in path.parts:
                    continue
                records.append({"key": identity, "provider": provider, **workspace,
                                "modified": modified, "path": path,
                                "session": identity, "child": child})
                if specialist_role:
                    records[-1]["specialistRole"] = specialist_role
                if child:
                    records[-1]["key"] = identity + ":" + path.stem.lower()
        except (OSError, ValueError, TypeError, RecursionError):
            partial = True
    if provider == "Claude Code":
        claude_subagent_roles(records, root, time.time())
    return records, "unavailable" if errors and not candidates else "scanned", partial or bool(errors)


class Discovery:
    def __init__(self, codex_root=None, claude_root=None, custom=(), collector=collect_processes, interval=5, codex_home=None, gemini_root=None):
        if codex_home is not None:
            profile = Path(codex_home)
        elif codex_root is not None:
            profile = Path(codex_root).parent
        else:
            profile = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        profile = profile.resolve()
        self.roots = {"Codex": Path(codex_root) if codex_root is not None else profile / "sessions",
                      "Claude Code": Path(claude_root) if claude_root is not None else Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "projects",
                      "Gemini CLI": Path(gemini_root) if gemini_root is not None else Path(os.environ.get("GEMINI_CLI_HOME", str(Path.home()))) / ".gemini" / "tmp"}
        self.custom = tuple(process_rule(value) for value in custom)
        self.collector, self.interval = collector, interval
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.cache = None
        self.scanned = 0.0
        self.heartbeats = {}
        self._questions = {}  # Private bounded question/reply bodies; never enter view/SSE.
        self.handoffs = {}
        self._records, self._base_entries, self._activity_cache = [], {}, {}
        self._live_stop = None
        self._inventory_thread = None
        self.codex_home = profile
        self._codex_live_at, self._codex_live = 0.0, []

    def _codex_runtime(self, now):
        """Read only thread identity and timing from Codex's local runtime databases."""
        if time.monotonic() - self._codex_live_at < .5:
            return self._codex_live
        self._codex_live_at, self._codex_live = time.monotonic(), []
        home = self.codex_home
        def latest(kind):
            candidates = [path for path in home.glob(kind + "_*.sqlite")
                          if re.fullmatch(kind + r"_[0-9]+\.sqlite", path.name)
                          and safe_path(path, home) and path.is_file()]
            return max(candidates, key=lambda path: path.stat().st_mtime) if candidates else None
        try:
            logs_path = latest("logs")
        except OSError:
            return []
        try:
            state_path = latest("state")
        except OSError:
            state_path = None
        try:
            with ExitStack() as stack:
                logs = None
                if logs_path is not None:
                    logs = stack.enter_context(closing(sqlite3.connect(logs_path.as_uri() + "?mode=ro", uri=True, timeout=.1)))
                    logs.execute("PRAGMA query_only=ON")
                state = None
                if state_path is not None:
                    try:
                        candidate = sqlite3.connect(state_path.as_uri() + "?mode=ro", uri=True, timeout=.1)
                        stack.callback(candidate.close)
                        candidate.execute("PRAGMA query_only=ON")
                        state = candidate
                    except sqlite3.Error:
                        pass  # Session identity still comes from the runtime log.
                rows = logs.execute("SELECT thread_id, ts, target FROM "
                                    "(SELECT id, thread_id, ts, target FROM logs ORDER BY id DESC LIMIT 4096) "
                                    "WHERE ts >= ? AND thread_id IS NOT NULL "
                                    "AND target IN ('codex_core::session::turn', 'codex_core::tools::parallel') "
                                    "ORDER BY id DESC LIMIT 256", (now - 120,)).fetchall() if logs is not None else []
                history = {}
                for identity, at, target in rows:
                    if not isinstance(identity, str) or not UUID.fullmatch(identity) or not isinstance(at, (int, float)) or not 0 <= now - at <= 120:
                        continue
                    if identity not in history and len(history) >= 32:
                        break
                    history.setdefault(identity, []).append((at, target))
                for identity, events in history.items():
                    metadata = None
                    if state is not None:
                        try:
                            try:
                                metadata = state.execute("SELECT cwd, agent_role, agent_path FROM threads WHERE id=?", (identity,)).fetchone()
                            except sqlite3.Error:
                                metadata = state.execute("SELECT cwd, agent_role FROM threads WHERE id=?", (identity,)).fetchone()
                        except sqlite3.Error:
                            state = None  # Older/newer state schemas may not expose thread metadata.
                    workspace = providers.workspace_identity(metadata[0] if metadata else None)
                    role = metadata[1] if metadata and metadata[1] in ROLES else codex_agent_role(metadata[2]) if metadata and len(metadata) > 2 else None
                    recent = [{"at": timestamp(at), "label": "Tool activity" if target == "codex_core::tools::parallel" else "Turn activity"}
                              for at, target in reversed(events[:8])]
                    self._codex_live.append({"id": opaque("Codex", identity.lower()), "provider": "Codex",
                                             "label": "Codex session " + opaque("Codex", identity.lower())[:8],
                                             "kind": "session", "status": "event-waiting",
                                             **workspace, "pid": None, "parentPid": None,
                                             "role": role, "action": None,
                                             "recentEvents": recent,
                                             "updatedAt": timestamp(events[0][0]),
                                             "evidence": "Codex local runtime activity observed; current task state unavailable"})
                if state is not None:
                    try:
                        threads = state.execute("SELECT id, cwd, agent_role, agent_path, updated_at_ms, archived "
                                                "FROM threads WHERE updated_at_ms >= ? ORDER BY updated_at_ms DESC LIMIT 32",
                                                (int((now - 120) * 1000),)).fetchall()
                    except sqlite3.Error:
                        threads = []  # Older state schemas still use the runtime log above.
                    for identity, cwd, agent_role, agent_path, updated_ms, archived in threads:
                        if (identity in history or archived or not isinstance(identity, str) or not UUID.fullmatch(identity)
                                or type(updated_ms) is not int or not 0 <= now - updated_ms / 1000 <= 120):
                            continue
                        role = agent_role if agent_role in ROLES else codex_agent_role(agent_path)
                        self._codex_live.append({"id": opaque("Codex", identity.lower()), "provider": "Codex",
                                                 "label": "Codex session " + opaque("Codex", identity.lower())[:8],
                                                 "kind": "session", "status": "event-waiting",
                                                 **providers.workspace_identity(cwd), "pid": None, "parentPid": None,
                                                 "role": role, "action": None,
                                                 "recentEvents": [{"at": timestamp(updated_ms / 1000), "label": "Session updated"}],
                                                 "updatedAt": timestamp(updated_ms / 1000),
                                                 "evidence": "Codex local thread metadata recently updated; current task state unavailable"})
        except (OSError, sqlite3.Error, ValueError, TypeError):
            self._codex_live = []
        return self._codex_live

    def heartbeat(self, data):
        fields = {"provider", "sessionId", "state", "workspace", "pid"}
        optional = {"role", "taskId", "handoffTo", "eventId", "taskLabel", "action", "targetProvider", "targetSessionId", "targetJobId", "awaitingHuman", "question", "acceptsReplies"}
        if not isinstance(data, dict) or not fields <= set(data) or set(data) - fields - optional:
            raise ValueError("Invalid heartbeat fields")
        if (not isinstance(data["provider"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", data["provider"])
                or not isinstance(data["sessionId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data["sessionId"])
                or data["state"] not in ("working", "waiting", "idle", "ended")
                or not isinstance(data["workspace"], str) or len(data["workspace"]) > 2048
                or (data["pid"] is not None and (type(data["pid"]) is not int or not 0 < data["pid"] < 2**32))):
            raise ValueError("Invalid heartbeat metadata")
        if any(name in data and (not isinstance(data[name], str) or data[name] not in ROLES) for name in ("role", "handoffTo")):
            raise ValueError("Invalid department role")
        if "awaitingHuman" in data and (type(data["awaitingHuman"]) is not bool or data["awaitingHuman"] and data["state"] != "waiting"):
            raise ValueError("A human-input wait requires a waiting state")
        if {"question", "acceptsReplies"} & set(data) and (data.get("awaitingHuman") is not True or data["state"] != "waiting"):
            raise ValueError("Question fields require an explicit human-input wait")
        if "acceptsReplies" in data and type(data["acceptsReplies"]) is not bool:
            raise ValueError("Invalid reply capability")
        question = validate_question(data["question"]) if "question" in data else None
        if any(name in data and (not isinstance(data[name], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", data[name])) for name in ("taskId", "eventId")):
            raise ValueError("Invalid workflow reference")
        if "handoffTo" in data and not {"role", "taskId", "eventId"} <= set(data):
            raise ValueError("Handoff requires role, taskId and eventId")
        if "eventId" in data and "handoffTo" not in data:
            raise ValueError("Event reference requires a handoff")
        if any(field in data for field in ("taskLabel", "action", "targetProvider", "targetSessionId", "targetJobId")) and not {"role", "taskId"} <= set(data):
            raise ValueError("Work details require role and taskId")
        if "taskLabel" in data and (not isinstance(data["taskLabel"], str) or not 1 <= len(data["taskLabel"]) <= 100 or not data["taskLabel"].strip() or any(ord(c) < 32 or ord(c) == 127 for c in data["taskLabel"])):
            raise ValueError("Invalid short task label")
        if "action" in data and data["action"] not in ("planning", "designing", "coding", "reviewing", "testing", "auditing", "helping", "command", "research", "tool", "coordination", "reporting"):
            raise ValueError("Invalid work action")
        target_fields = {"targetProvider", "targetSessionId"}
        if "targetJobId" in data:
            if (target_fields & set(data) or not isinstance(data["targetJobId"], str) or not re.fullmatch(r"[a-f0-9]{32}", data["targetJobId"])
                    or (data.get("action") != "helping" and "handoffTo" not in data)):
                raise ValueError("Invalid or ambiguous native colleague reference")
        elif target_fields & set(data):
            if not target_fields <= set(data) or (data.get("action") != "helping" and "handoffTo" not in data):
                raise ValueError("A colleague target requires both references and helping or handoff")
            if (not isinstance(data["targetProvider"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", data["targetProvider"])
                    or not isinstance(data["targetSessionId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data["targetSessionId"])):
                raise ValueError("Invalid colleague reference")
        elif data.get("action") == "helping":
            raise ValueError("Helping requires a specific colleague")
        provider = provider_label(data["provider"])
        identity = data["sessionId"].lower() if UUID.fullmatch(data["sessionId"]) else data["sessionId"]
        key = opaque(provider, identity)
        task_ref = opaque("task", data["taskId"]) if "taskId" in data else None
        target_identity = data.get("targetSessionId", "")
        if UUID.fullmatch(target_identity):
            target_identity = target_identity.lower()
        target_ref = data.get("targetJobId") or (opaque(provider_label(data["targetProvider"]), target_identity) if target_fields <= set(data) else None)
        target_kind = "job" if "targetJobId" in data else "session" if target_ref else None
        if target_kind == "session" and target_ref == key:
            raise ValueError("A session cannot target itself")
        with self.lock:
            now = time.monotonic()
            self.handoffs = {k: v for k, v in self.handoffs.items() if now - v["seen"] <= 300}
            event_key = opaque(key, data["eventId"]) if "handoffTo" in data else None
            event = {"id": event_key, "sourceId": key, "provider": provider, "fromRole": data.get("role"),
                     "toRole": data.get("handoffTo"), "taskRef": task_ref, "taskLabel": data.get("taskLabel"), "targetRef": target_ref, "targetKind": target_kind}
            if event_key in self.handoffs and self.handoffs[event_key]["event"] != event:
                raise ValueError("Handoff event reference conflicts with retained metadata")
            self.heartbeats = {k: v for k, v in self.heartbeats.items() if time.monotonic() - v["seen"] <= 300}
            if key not in self.heartbeats and len(self.heartbeats) >= RECORD_LIMIT:
                raise ValueError("Heartbeat registry is full")
            if question:
                self._publish_question(key, question["text"], question["choices"],
                                       "adapter" if data.get("acceptsReplies", False) else "copy",
                                       ["heartbeat", question["id"]], now)
            else:
                self._questions.pop(key, None)
            self.heartbeats[key] = {"provider": provider, "state": data["state"], **providers.workspace_identity(data["workspace"]),
                                    "pid": data["pid"], "seen": now, "updatedAt": timestamp(), "role": data.get("role"), "taskRef": task_ref,
                                    "taskLabel": data.get("taskLabel"), "action": data.get("action"), "targetRef": target_ref, "targetKind": target_kind,
                                    "awaitingHuman": data.get("awaitingHuman", False),
                                     "workflow": bool(data.get("handoffTo") or data.get("awaitingHuman"))}
            if event_key and event_key not in self.handoffs:
                self.handoffs[event_key] = {"event": event, "seen": now, "at": timestamp()}
                if len(self.handoffs) > 80:
                    del self.handoffs[next(iter(self.handoffs))]
        return key

    def _scan(self):
        rows, warnings, entries, coverage, partial = [], [], {}, [], False
        try:
            rows, partial = self.collector()
            if not isinstance(rows, list) or len(rows) > PROCESS_LIMIT:
                raise ValueError()
        except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
            rows = []
            warnings.append("OS process scanning unavailable. Process activity cannot be verified.")
            partial = True
        now = time.time()
        records = []
        for provider, root in self.roots.items():
            try:
                found, status, limited = session_records(provider, root)
            except (OSError, ValueError, RecursionError):
                found, status, limited = [], "unavailable", True
            records.extend(found)
            coverage.append({"provider": provider, "records": status})
            partial = partial or limited
        for record in sorted(records, key=lambda record: record["modified"], reverse=True):
            key = opaque(record["provider"], record["key"])
            if key in entries:
                continue
            label = record["provider"] + (" agent " if record.get("child") else " session ") + key[:8]
            entries[key] = {"id": key, "provider": record["provider"], "label": label,
                            "kind": "session", "status": "recent" if 0 <= now - record["modified"] < 300 else "recorded",
                            "workspace": record["workspace"], "workspaceId": record.get("workspaceId"), "pid": None, "parentPid": None,
                            "updatedAt": timestamp(record["modified"]), "evidence": "Local session metadata; runtime activity unknown"}
            if record.get("child"):
                entries[key]["parentId"] = opaque(record["provider"], record["session"])
        for process in rows:
            if not isinstance(process, dict) or type(process.get("pid")) is not int or not 0 < process["pid"] < 2**32 or not isinstance(process.get("name"), str):
                continue
            provider, tokens = recognize(process, self.custom)
            if not provider:
                continue
            identity = session_argument(tokens)
            key = opaque(provider, identity) if identity else opaque(provider, "pid-" + str(process["pid"]))
            entry = entries.get(key, {})
            entries[key] = {"id": key, "provider": provider, "label": entry.get("label", provider + " process " + str(process["pid"])),
                            "kind": "session" if identity else "process", "status": "running", "workspace": entry.get("workspace", "Unknown"),
                            "workspaceId": entry.get("workspaceId"),
                            "pid": process["pid"], "parentPid": process.get("parent") if type(process.get("parent")) is int else None,
                            "updatedAt": timestamp(now), "evidence": "Session ID matched a live process" if identity else "OS process exists; its internal session count and task activity are unknown"}
        base = deepcopy(entries)
        return {"entries": list(entries.values()), "partial": partial, "warnings": warnings, "coverage": coverage,
                "scannedAt": timestamp(now), "_records": records, "_base_entries": base}

    def _apply_activity(self, entries, records, now, warnings, cache=True, runtime_roles=None):
        fresh = []
        for record in records:
            if record["provider"] == "Claude Code" and not record.get("child") and record["path"].stem.lower() != record["key"]:
                continue
            try:
                info = record["path"].stat(follow_symlinks=False)
                cache_key = (record["provider"], record["key"], str(record["path"]))
                pending = cache and self._activity_cache.get(cache_key)
                pending = bool(pending and pending[1] and pending[1].get("awaitingHuman"))
                if stat.S_ISREG(info.st_mode) and (0 <= now - info.st_mtime <= ACTIVITY_TTL or pending):
                    fresh.append(({**record, "modified": info.st_mtime, "pending": pending}, (info.st_mtime_ns, info.st_size, info.st_ino)))
            except OSError:
                continue
        fresh.sort(key=lambda pair: (pair[0]["pending"], pair[0]["modified"]), reverse=True)
        limited = len(fresh) > ACTIVITY_FILES
        warning = "Tool activity scan limited to twenty-four session records, prioritizing pending questions and recent files."
        if limited and warning not in warnings:
            warnings.append(warning)
        examined, retained = set(), {}
        for record, fingerprint in fresh[:ACTIVITY_FILES]:
            key = opaque(record["provider"], record["key"])
            if key in examined or key not in entries:
                continue
            examined.add(key)
            entry = entries[key]
            # The same bounded runtime read supplies original specialist identity
            # before generic tool classification. Actual typed operations still win.
            declared_role = (runtime_roles or {}).get(key) if record["provider"] == "Codex" else None
            declared_role = declared_role if declared_role in ROLES else record.get("specialistRole")
            record = {**record, "specialistRole": declared_role}
            fingerprint = (*fingerprint, declared_role)
            # Transcript changes may not advance the classified task timestamp.
            # Share only file identity here; text stays in the selected endpoint.
            entry["transcriptRevision"] = f"{fingerprint[0]}:{fingerprint[1]}:{fingerprint[2]}"
            entry["transcriptLive"] = now - record["modified"] <= 30
            matched = entry["status"] == "running" and entry["kind"] == "session"
            cache_key = (record["provider"], record["key"], str(record["path"]))
            cached = self._activity_cache.get(cache_key) if cache else None
            if cached and cached[0] == fingerprint:
                activity = cached[1]
                if activity and not activity.get("awaitingHuman") and not 0 <= now - datetime.fromisoformat(activity["updatedAt"]).timestamp() <= (30 if activity["status"] == "event-working" and activity["role"] is None else ACTIVITY_TTL):
                    activity = None
                elif activity:
                    activity = {**activity, "recentEvents": [event for event in activity.get("recentEvents", [])
                                                         if 0 <= now - datetime.fromisoformat(event["at"]).timestamp() <= ACTIVITY_TTL]}
            else:
                activity = tool_activity(record, self.roots[record["provider"]], now, cached[1] if cached else None)
            if activity and activity.get("awaitingHuman") and not matched:
                # A file alone cannot prove the session is still open forever.
                # Keep unlinked questions briefly, then let the avatar depart.
                age = now - record["modified"]
                if age > (30 if record["provider"] == "Claude Code" else ACTIVITY_TTL):
                    activity = None
            retained[cache_key] = (fingerprint, activity)
            if (activity and record["provider"] == "Claude Code" and not matched and activity["status"] == "event-working"
                    and now - datetime.fromisoformat(activity["updatedAt"]).timestamp() > 30):
                activity = None
            lifecycle_wait = bool(activity and activity["status"] == "event-waiting" and activity.get("recentEvents")
                                  and activity["recentEvents"][-1]["label"] in ("Turn finished", "Turn interrupted")
                                  and 0 <= now - datetime.fromisoformat(activity["recentEvents"][-1]["at"]).timestamp() <= ACTIVITY_TTL)
            if activity and (matched or activity["status"] == "event-working" or activity.get("awaitingHuman") or lifecycle_wait):
                entry.update({key: value for key, value in activity.items() if key != "_questionCall"})
                if record.get("specialistRole"):
                    entry["reportedRole"] = record["specialistRole"]
                    entry["evidence"] = ("Claude specialist role observed in parent Agent event; department follows actual current activity"
                                         if record["provider"] == "Claude Code" else entry["evidence"] + "; provider specialist metadata observed")
                if not matched:
                    entry["evidence"] += "; process linkage unknown"
        if cache:
            self._activity_cache = retained
        return limited

    def _install(self, snapshot):
        self._records = snapshot.pop("_records", [])
        self._base_entries = snapshot.pop("_base_entries", {})
        self.cache = snapshot
        self.scanned = time.monotonic()

    def enable_live(self):
        with self.lock:
            if self._live_stop is not None and not self._live_stop.is_set():
                return
            stop = threading.Event()
            self._live_stop = stop
        def inventory():
            while not stop.wait(max(5, self.interval)):
                # Expensive OS/history enumeration never blocks fast live activity reads.
                snapshot = self._scan()
                with self.lock:
                    if stop.is_set():
                        break
                    self._install(snapshot)
        self._inventory_thread = threading.Thread(target=inventory, daemon=True, name="office-inventory")
        self._inventory_thread.start()

    def disable_live(self):
        if self._live_stop is not None:
            self._live_stop.set()
        if self._inventory_thread is not None:
            self._inventory_thread.join(timeout=1)

    def transcript(self, entry_id):
        """Return only the selected exact session's local file tail."""
        if not isinstance(entry_id, str) or not re.fullmatch(r"[a-f0-9]{32}", entry_id):
            return {"available": False, "reason": "Unknown session."}
        with self.lock:
            record = next((item for item in self._records
                           if opaque(item["provider"], item["key"]) == entry_id), None)
            root = self.roots[record["provider"]] if record else None
        if record is None:
            return {"available": False, "reason": "This session has no readable transcript. Its provider may still be streaming only to the extension."}
        return session_transcript(record, root)

    def _prune_questions(self, now):
        self._questions = {key: value for key, value in self._questions.items() if 0 <= now - value["seen"] <= 300}

    def _publish_question(self, entry_id, text, choices, delivery, source, now):
        self._prune_questions(now)
        signature = opaque(entry_id, json.dumps([source, text, choices, delivery], ensure_ascii=False, separators=(",", ":")))
        previous = self._questions.get(entry_id)
        if previous and previous["signature"] == signature:
            previous["seen"] = now
            return previous
        if entry_id not in self._questions and len(self._questions) >= RECORD_LIMIT:
            raise ConferenceError(503, "Private question capacity reached")
        question = {"questionId": secrets.token_hex(16), "text": text, "choices": deepcopy(choices),
                    "delivery": delivery, "answer": None, "seen": now,
                    "signature": signature, "adapter": source[0] == "heartbeat"}
        self._questions[entry_id] = question
        return question

    def _current_question(self, entry_id):
        current = next((entry for entry in self.view()["entries"] if entry["id"] == entry_id), None)
        now = time.monotonic()
        self._prune_questions(now)
        if not current or not current.get("awaitingHuman"):
            self._questions.pop(entry_id, None)
            return None
        beat = self.heartbeats.get(entry_id)
        if beat and 0 <= now - beat["seen"] <= 30:
            question = self._questions.get(entry_id)
            return question if question and question["adapter"] else None
        record = next((item for item in self._records if opaque(item["provider"], item["key"]) == entry_id), None)
        if record is None:
            self._questions.pop(entry_id, None)
            return None
        question = session_question(record, self.roots[record["provider"]])
        if question is None:
            self._questions.pop(entry_id, None)
            return None
        return self._publish_question(entry_id, question["text"], question["choices"], "copy", question["source"], now)

    def question(self, entry_id):
        with self.lock:
            question = self._current_question(entry_id)
            if question is None:
                return {"available": False, "reason": "No readable question is confirmed for this waiting session."}
            return {"available": True, **{key: deepcopy(question[key]) for key in ("questionId", "text", "choices", "delivery")},
                    "answer": {key: question["answer"][key] for key in ("id", "status")} if question["answer"] else None}

    def answer(self, entry_id, data):
        if (not isinstance(data, dict) or set(data) != {"questionId", "text"}
                or not isinstance(data["questionId"], str) or not re.fullmatch(r"[a-f0-9]{32}", data["questionId"])
                or not bounded_text(data["text"], ANSWER_TEXT)):
            raise ValueError("Invalid bounded answer")
        with self.lock:
            question = self._current_question(entry_id)
            if question is None or question["questionId"] != data["questionId"]:
                raise ConferenceError(409, "The question changed or is no longer available")
            if question["delivery"] != "adapter":
                raise ConferenceError(409, "This session requires copying the answer to its provider")
            answer = question["answer"]
            if answer and answer["text"] != data["text"]:
                raise ConferenceError(409, "An answer is already queued for this question")
            if answer is None:
                answer = question["answer"] = {"id": secrets.token_hex(16), "text": data["text"], "status": "queued"}
            return {key: answer[key] for key in ("id", "status")}

    def reply(self, entry_id):
        with self.lock:
            question = self._current_question(entry_id)
            answer = question.get("answer") if question and question["delivery"] == "adapter" else None
            if not answer or answer["status"] != "queued":
                return {"available": False}
            return {"available": True, "id": answer["id"], "questionId": question["questionId"], "text": answer["text"]}

    def acknowledge(self, entry_id, data):
        if (not isinstance(data, dict) or set(data) != {"id", "questionId"}
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value) for value in data.values())):
            raise ValueError("Invalid acknowledgement")
        with self.lock:
            question = self._current_question(entry_id)
            answer = question.get("answer") if question else None
            if (not question or question["delivery"] != "adapter" or not answer
                    or question["questionId"] != data["questionId"] or answer["id"] != data["id"]):
                raise ConferenceError(409, "The queued reply changed or is no longer available")
            answer["status"] = "acknowledged"
            return {"id": answer["id"], "status": answer["status"]}

    def view(self):
        with self.lock:
            streaming = self._live_stop is not None and not self._live_stop.is_set()
            if self.cache is None or not streaming and time.monotonic() - self.scanned >= self.interval:
                self._install(self._scan())
            result = deepcopy(self.cache)
            runtime_entries = self._codex_runtime(time.time())
            runtime_roles = {entry["id"]: entry.get("role") for entry in runtime_entries}
            entries = deepcopy(self._base_entries)
            result["partial"] = self._apply_activity(entries, self._records, time.time(), result["warnings"],
                                                     runtime_roles=runtime_roles) or result["partial"]
            for runtime in runtime_entries:
                previous = entries.get(runtime["id"], {})
                if previous and previous.get("workspaceId") is None and runtime["workspaceId"] is not None:
                    previous.update({key: runtime[key] for key in ("workspace", "workspaceId")})
                if previous.get("status") in ("event-working", "event-waiting"):
                    continue  # Structured lifecycle events have more specific state.
                if runtime["workspaceId"] is None and previous.get("workspaceId") is not None:
                    runtime = {**runtime, **{key: previous[key] for key in ("workspace", "workspaceId")}}
                entries[runtime["id"]] = {**previous, **runtime,
                                          "pid": previous.get("pid"), "parentPid": previous.get("parentPid")}
            for key, beat in self.heartbeats.items():
                age = time.monotonic() - beat["seen"]
                if age > 300:
                    continue
                old = entries.get(key, {})
                if age > 30 and old.get("status", "").startswith("event-"):
                    continue
                state = "stale" if age > 30 else beat["state"]
                adapter = {"id": key, "provider": beat["provider"], "label": old.get("label", beat["provider"] + " session " + key[:8]),
                                "kind": "session", "status": "adapter-" + state, "workspace": beat["workspace"], "workspaceId": beat["workspaceId"], "pid": beat["pid"],
                                "role": beat["role"] if age <= 30 else None, "taskRef": beat["taskRef"] if age <= 30 else None,
                                "awaitingHuman": beat.get("awaitingHuman", False) if age <= 30 else False,
                                "taskLabel": beat.get("taskLabel") if age <= 30 else None, "action": beat.get("action") if age <= 30 else None,
                                "targetRef": beat.get("targetRef") if age <= 30 else None,
                                "targetKind": beat.get("targetKind") if age <= 30 else None,
                                "parentPid": old.get("parentPid"), "updatedAt": beat["updatedAt"], "evidence": "Adapter-reported state" if age <= 30 else "Heartbeat expired; current activity unknown"}
                # A generic installed hook reports presence/lifecycle, not the
                # more specific command or human-input state in the same local
                # transcript. Explicit end and explicit workflow stay authoritative.
                metadata = {field: old[field] for field in ("transcriptRevision", "transcriptLive", "parentId", "reportedRole") if field in old}
                adapter.update(metadata)
                if adapter["workspaceId"] is None and old.get("workspaceId") is not None:
                    adapter.update({field: old[field] for field in ("workspace", "workspaceId")})
                observed = old.get("status") in ("event-working", "event-waiting")
                try:
                    observed_at = datetime.fromisoformat(old["updatedAt"]).timestamp() if observed else 0
                    beat_at = datetime.fromisoformat(beat["updatedAt"]).timestamp()
                    fresh_observed = observed and 0 <= time.time() - observed_at <= ACTIVITY_TTL
                except (KeyError, ValueError, TypeError):
                    fresh_observed, observed_at, beat_at = False, 0, 0
                generic = beat.get("action") not in activity_rules.ROLE_ACTION.values() and not beat.get("workflow")
                latest_event = old.get("recentEvents", [])[-1:] or [{}]
                if state == "idle" and generic and fresh_observed and latest_event[0].get("label") in ("Turn finished", "Turn interrupted") and beat["provider"] in ("Codex", "Claude Code"):
                    # Preserve timestamped fixed lifecycle evidence even when a
                    # fast turn starts and ends between two office observations.
                    adapter["recentEvents"] = deepcopy(old.get("recentEvents", []))
                protect_question = old.get("awaitingHuman") is True
                protect_operation = old.get("action") in activity_rules.ROLE_ACTION.values() and old.get("status") == "event-working" and (state in ("working", "waiting") or observed_at > beat_at)
                if beat["provider"] in ("Codex", "Claude Code") and state != "ended" and age <= 30 and fresh_observed and generic and (protect_question or protect_operation):
                    for field in ("status", "role", "action", "taskLabel", "taskRef", "updatedAt", "recentEvents", "evidence", "awaitingHuman", "awaitingHumanMode"):
                        if field in old:
                            adapter[field] = deepcopy(old[field])
                entries[key] = adapter
            working_children = {}
            for entry in entries.values():
                parent = entry.get("parentId")
                if parent and entry["status"] in ("event-working", "adapter-working"):
                    working_children[parent] = working_children.get(parent, 0) + 1
            for parent, count in working_children.items():
                if parent in entries:
                    entries[parent]["activeChildCount"] = count
            ordered = sorted(entries.values(), key=lambda e: e["updatedAt"], reverse=True)
            ordered.sort(key=lambda e: e["status"] in ("recorded", "recent", "adapter-stale", "adapter-ended"))
            result["partial"] = result["partial"] or len(ordered) > RECORD_LIMIT
            result["entries"] = ordered[:RECORD_LIMIT]
            result["handoffs"] = [{**v["event"], "at": v["at"]} for v in self.handoffs.values() if time.monotonic() - v["seen"] <= 300]
            result["token"] = self.token
            result["supported"] = list(PROVIDERS) + [provider for provider, _ in self.custom if provider not in PROVIDERS]
            result["limitations"] = "Codex, Claude Code and Gemini CLI local records appear automatically, including Claude subagents. Other hidden or cloud-only sessions need a provider activity source. Process existence alone cannot reveal task details."
            self._prune_questions(time.monotonic())
            for key, question in list(self._questions.items()):
                beat = self.heartbeats.get(key)
                if not entries.get(key, {}).get("awaitingHuman") or question["adapter"] and (not beat or time.monotonic() - beat["seen"] > 30):
                    self._questions.pop(key, None)
            return result
