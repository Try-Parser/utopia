"""Bounded local activity classification. Inputs are data, never executed or exported."""
import json
import re
import shlex


ROLES = ("planner", "designer", "builder", "reviewer", "qa", "security")
ACTIONS = ("planning", "designing", "coding", "reviewing", "testing", "auditing",
           "helping", "command", "research", "tool", "coordination", "reporting")
ROLE_ACTION = dict(zip(ROLES, ACTIONS[:6]))
ROLE_LABELS = {"planner": "Planning work", "designer": "Designing interface", "builder": "Editing files",
          "reviewer": "Reviewing code", "qa": "Running verification", "security": "Auditing security"}
LABELS = frozenset(ROLE_LABELS.values()) | {"Using terminal", "Reading project files", "Waiting for agents",
                                             "Coordinating agents", "Researching", "Using tool"}
MAX_INPUT = 32768
EDIT = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}
READ = {"Read", "Grep", "Glob", "read_file", "list_files"}
PLAN = {"TodoWrite", "update_plan", "EnterPlanMode", "ExitPlanMode"}
COORDINATE = {"Agent", "Task", "collaboration.wait_agent", "collaboration.send_message",
              "collaboration.followup_task", "collaboration.spawn_agent"}
TERMINAL = {"write_stdin", "Bash", "exec_command", "command_execution", "shell_command", "PowerShell"}


def result(role=None, action=None, label=None, reason="unknown"):
    return {"role": role, "action": action, "label": label, "reason": reason}


def intent_role(text):
    """Only explicit current assistant work intent; callers must exclude user text."""
    if not isinstance(text, str) or not 0 < len(text) <= 8000:
        return None
    # First clause only: a later planned step is not current work. Negated and
    # conditional prose cannot establish a department.
    clause = re.split(r"[\n.!?;]|\b(?:then|after|later)\b", text, maxsplit=1, flags=re.I)[0].strip()
    if re.search(r"\b(?:not|never|if|might|could)\b", clause, re.I):
        return None
    clause = re.sub(r"^I(?:['’](?:ll|m)| will| am)\s+", "", clause, flags=re.I)
    rules = (("security", r"^(?:audit(?:ing)? (?:security|dependencies|vulnerabilities)|independent security audit|check(?:ing)? (?:the )?(?:dependencies|vulnerabilities|security)|(?:run(?:ning)?|perform(?:ing)?) (?:a |the )?(?:security|vulnerability|dependency) (?:scan|audit))\b"),
             ("qa", r"^check(?:ing)? (?:the )?(?:running )?(?:tests?|test results|verification|(?:build|test)(?:/(?:build|test))? results)\b"),
             ("reviewer", r"^check(?:ing)? (?:the )?(?:code|changes|diff|pull request|PR)\b"),
             ("designer", r"^refin(?:e|ing) (?:the |a )?(?:interface|layout|wireframes?|mockups?)\b"),
             ("planner", r"^break(?:ing)? (?:the |a )?task into steps\b"),
             ("qa", r"^(?:run(?:ning)?|execut(?:e|ing)|verify(?:ing)?|validat(?:e|ing)) (?:the |a )?(?:(?:browser|integration|unit) tests|tests?|test suite|lint|typecheck|verification|build)\b"),
             ("reviewer", r"^(?:review(?:ing)?|inspect(?:ing)?) (?:the |a )?(?:code|changes|diff|pull request|PR)\b"),
             ("designer", r"^(?:design(?:ing)?|creat(?:e|ing)) (?:the |a )?(?:wireframes?|mockups?|interface|design system)\b"),
             ("planner", r"^(?:plan(?:ning)?|research(?:ing)?|coordinat(?:e|ing))\b"),
             ("builder", r"^(?:implement(?:ing)?|edit(?:ing)?|writ(?:e|ing)|fix(?:ing)?) (?:the |a )?(?:code|implementation|feature|files?|bug)\b"))
    return next((role for role, pattern in rules if re.search(pattern, clause, re.I)), None)


def assistant_intent(blocks):
    """Consume only assistant text supplied by a trusted parser; retain no text."""
    if isinstance(blocks, list):
        text = "\n".join(block["text"] for block in blocks[:24] if isinstance(block, dict)
                         and block.get("type") in ("text", "output_text") and isinstance(block.get("text"), str))
    else:
        text = blocks if isinstance(blocks, str) else ""
    role = intent_role(text)
    return ROLE_LABELS[role] if role else None


def _tokens(command):
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace = " \t\r\n"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    lexer.escape = ""
    tokens = list(lexer)
    return tokens if len(tokens) <= 512 else []


def _executable(value):
    return value.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe").removesuffix(".cmd")


def _command_parts(command):
    # Preserve quote origin until shell separators have been identified. shlex
    # alone loses it: echo ";" pytest is one echo, never a pytest invocation.
    parts, start, quote, escaped = [], 0, None, False
    for index, char in enumerate(command):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'" and index + 1 < len(command) and command[index + 1] in "\\\"';&|\n":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char in ";&|\n":
            if command[start:index].strip():
                parts.append(command[start:index])
            start = index + 1
    if quote:
        return []
    if command[start:].strip():
        parts.append(command[start:])
    return parts[-32:]


def _command_role(command, context=None, depth=0):
    if not isinstance(command, str) or len(command) > MAX_INPUT or depth > 5:
        return None
    if "$(" in command or "`" in command:
        return None  # Dynamic substitutions are not statically classified.
    try:
        pieces = [_tokens(piece) for piece in _command_parts(command)]
    except ValueError:
        return None
    # Latest actual operation wins; don't scan filename/string arguments for
    # command names. Commands after cd/env setup are classified independently.
    answer = None
    for words in pieces:
        while words and re.fullmatch(r"[A-Za-z_][\w]*=.*", words[0], re.S):
            words = words[1:]
        if not words:
            continue
        name = _executable(words[0])
        if name in ("cd", "set", "export", "set-location"):
            continue
        if name in ("env", "sudo", "command", "timeout"):
            j = 1
            while j < len(words) and (words[j].startswith("-") or "=" in words[j] or name == "timeout" and re.fullmatch(r"\d+[smh]?", words[j])):
                j += 1
            answer = _command_role(shlex.join(words[j:]), context, depth + 1)
            continue
        args = [word.lower() for word in words[1:]]
        if name in ("bash", "sh", "zsh", "pwsh", "powershell", "cmd"):
            marker = next((i for i, arg in enumerate(args) if arg in ("-c", "-lc", "-command", "/c")), None)
            answer = _command_role(" ".join(words[marker + 2:]), context, depth + 1) if marker is not None else None
            continue
        if name in ("docker", "podman"):
            j = 1
            if j < len(words) and words[j].lower() == "compose":
                j += 1
            if j < len(words) and words[j].lower() in ("run", "exec"):
                j += 1
                with_value = {"-v", "--volume", "--mount", "-e", "--env", "-w", "--workdir", "--name", "--network", "--entrypoint", "-u", "--user", "-f", "--file", "-p", "--project-name"}
                while j < len(words) and words[j].startswith("-"):
                    j += 2 if words[j].split("=")[0] in with_value and "=" not in words[j] else 1
                # Exactly one image/service token; its name conveys no role.
                answer = _command_role(shlex.join(words[j + 1:]), context, depth + 1)
            else:
                answer = None
            continue
        if name in ("python", "python3", "py") and args:
            while args and args[0] in ("-u", "-b", "-i", "-e", "-s", "-o", "-oo"):
                args = args[1:]
            if args and args[0] == "-m" and len(args) > 1:
                name, args = args[1], args[2:]
            elif args and not args[0].startswith("-") and (_executable(args[0]) in ("check.py", "validate.py", "run_tests.py") or re.fullmatch(r"(?:test_[\w.-]+|[\w.-]+_test|run-qa-[\w.-]+)[.]py", _executable(args[0]))):
                answer = "qa"
                continue
        if name in ("npm", "pnpm", "yarn", "bun"):
            script = args[1] if args and args[0] in ("run", "run-script") and len(args) > 1 else args[0] if args else ""
            answer = "security" if script == "audit" else "qa" if re.fullmatch(r"(?:test|lint|typecheck|type-check|check|verify|build)(?::[\w.-]+)?", script) else None
        elif name in ("npx", "uv", "poetry", "pipenv"):
            nested = words[1:]
            if nested and nested[0] in ("run", "exec"):
                nested = nested[1:]
            answer = _command_role(shlex.join(nested), context, depth + 1)
        elif name in ("node", "nodejs"):
            # Running a conventional test entrypoint is an operation; merely
            # reading the same path or mentioning tests in -e text is not.
            answer = "qa" if args and (args[0] in ("--test", "--check", "-c") or not args[0].startswith("-") and re.search(r"[.](?:test|spec)[.](?:[cm]?js|[cm]?ts)$", args[0])) else None
        elif name in ("pytest", "unittest", "jest", "vitest", "mocha", "ruff", "eslint", "mypy", "tsc"):
            answer = "qa"
        elif name in ("semgrep", "trivy", "gitleaks", "bandit", "pip-audit", "safety"):
            answer = "security"
        elif name in ("playwright", "go", "cargo", "dotnet") and args and args[0] in ("test", "check", "clippy", "vet"):
            answer = "qa"
        elif name in ("mvn", "gradle", "gradlew") and any(arg in ("test", "verify", "check") for arg in args):
            answer = "qa"
        elif name == "git" and args and args[0] == "diff":
            answer = "qa" if "--check" in args else "reviewer" if context == "reviewer" else None
        else:
            answer = None
    return answer


def _js_calls(script):
    """Extract literal awaited tool arguments without executing JavaScript.

    Skip comments/string contents as code. Dynamic/conditional/control-flow
    scripts fail closed; no speculation about which branch executes.
    """
    pattern = re.compile(r"\s+|//[^\n]*|/\*[\s\S]*?\*/|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(?P<word>[A-Za-z_$][\w$]*)|[0-9]{1,12}|=>|.")
    tokens = []
    for match in pattern.finditer(script):
        text = match.group()
        if text.isspace() or text.startswith(("//", "/*")):
            continue
        if match.lastgroup == "string":
            content = text[1:-1]
            if text[0] == "`" and "${" in content:
                tokens.append(("dynamic", ""))
                continue
            escapes = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"', "`": "`"}
            content = re.sub(r"\\(.)", lambda m: escapes.get(m[1], "\\" + m[1]), content)
            tokens.append(("string", content))
        else:
            tokens.append(("code", text))
        if len(tokens) > 4096:
            return []
    if any(kind == "code" and value in ("if", "for", "while", "function", "switch", "=>", "eval") for kind, value in tokens):
        return []
    calls = []
    for i in range(len(tokens) - 5):
        if tokens[i:i + 3] != [("code", "await"), ("code", "tools"), ("code", ".")]:
            continue
        name = tokens[i + 3][1]
        if tokens[i + 4] != ("code", "("):
            continue
        if name in EDIT | PLAN:
            calls.append((name, {}))
        if name not in TERMINAL or tokens[i + 5] != ("code", "{"):
            continue
        level, args = 1, {}
        for j in range(i + 6, min(len(tokens) - 3, i + 256)):
            token = tokens[j]
            if token == ("code", "}"):
                level -= 1
                if not level:
                    break
            if level == 1 and token[1] in ("cmd", "command", "session_id") and tokens[j + 1] == ("code", ":") and tokens[j + 3] in (("code", ","), ("code", "}")):
                if tokens[j + 2][0] == "string":
                    args[token[1]] = tokens[j + 2][1]
                elif token[1] == "session_id" and tokens[j + 2][1].isdigit():
                    args["session_id"] = int(tokens[j + 2][1])
            if token == ("code", "{"):
                level += 1
        if args:
            calls.append((name, args))
    return calls[-16:]


def terminal_session(value):
    """Only a structured terminal handle, never raw command/output semantics."""
    if isinstance(value, str):
        if len(value) > MAX_INPUT:
            return None
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    handle = value.get("session_id") if isinstance(value, dict) else None
    return handle if type(handle) is int and 0 <= handle <= 9007199254740991 else None


def polled_session(tool, arguments):
    if tool in ("functions.exec", "exec") and isinstance(arguments, str) and len(arguments) <= MAX_INPUT:
        calls = _js_calls(arguments)
        return terminal_session(calls[-1][1]) if calls and calls[-1][0] == "write_stdin" else None
    return terminal_session(arguments) if tool.removeprefix("functions.") == "write_stdin" else None


def classify(tool, arguments=None, intent=None, declared_role=None):
    """Fixed safe metadata from actual operation, then current explicit intent."""
    if not isinstance(tool, str) or not 0 < len(tool) <= 160:
        return result(reason="invalid")
    if arguments is not None and not isinstance(arguments, (dict, str)):
        return result(reason="invalid")
    try:
        if len(arguments if isinstance(arguments, str) else json.dumps(arguments)) > MAX_INPUT:
            return result(reason="invalid")
    except (ValueError, TypeError, RecursionError):
        return result(reason="invalid")
    if isinstance(arguments, str) and tool not in ("functions.exec", "exec", "apply_patch"):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            arguments = {}
    tool = tool.removeprefix("tools.")
    tool = tool if tool == "functions.exec" else tool.removeprefix("functions.")
    context = intent_role(intent)
    declared = declared_role if isinstance(declared_role, str) and declared_role in ROLES else None
    fallback = context or declared
    why = "context" if context else "declared-specialist"
    if tool in EDIT:
        return result("builder", "coding", "Editing files", "tool")
    if tool in PLAN:
        return result("planner", "planning", "Planning work", "tool")
    if tool in COORDINATE:
        return result("planner", "coordination", "Waiting for agents" if tool.endswith("wait_agent") else "Coordinating agents", "tool")
    if tool in ("WebSearch", "WebFetch", "web_search"):
        return result("planner", "research", "Researching", "tool")
    if tool.startswith(("mcp__figma__", "mcp__figma_")) or tool in ("image_gen__imagegen", "designing"):
        return result("designer", "designing", "Designing interface", "tool")
    if tool in ("functions.exec", "exec") and isinstance(arguments, str):
        calls = _js_calls(arguments)
        if calls:
            name, data = calls[-1]
            return classify(name, data, intent, declared_role)
    if tool in TERMINAL:
        command = arguments.get("cmd", arguments.get("command")) if isinstance(arguments, dict) else None
        role = _command_role(command, fallback)
        if role:
            return result(role, ROLE_ACTION[role], ROLE_LABELS[role], "command")
        return result(fallback or "builder", ROLE_ACTION[fallback] if fallback else "command", "Using terminal", why if fallback else "terminal")
    if tool in READ:
        return result(fallback or "builder", ROLE_ACTION[fallback] if fallback else "research", "Reading project files", why if fallback else "tool")
    if fallback:
        return result(fallback, ROLE_ACTION[fallback], ROLE_LABELS[fallback], why)
    return result()
