"""Claude Code PreToolUse guard for coworker-triggered native runs (run as `python -I native_hook.py <config>`).

Windows has no OS sandbox for Claude, so this hook is the enforcement point for
the owner's two hard blocks: no deleting/truncating pre-existing local files or
folders, and no merge/push into protected branches (plus force pushes and ref
deletion). It denies with exit code 2 and a fixed reason; any guard failure also
denies (fail closed). Each denial appends {signal, tool} to the run's private
denial log; command text never leaves the hook. Shell spellings are unbounded,
so this is best-effort defense: the integrity snapshot around the run detects
what a missed spelling changed.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from teams_assistant.native_guard import (GuardRefusal, destructive_command, is_protected_branch,  # noqa: E402
                                          normalize_branch)



SHELL_TOOLS = ('bash', 'powershell', 'shell')
MAX_INPUT = 4 * 1024 * 1024
REASONS = {
    'file_delete': 'deleting files or folders', 'scripted_delete': 'deleting files from a script',
    'file_truncate': 'truncating files', 'find_delete': 'deleting files with find',
    'mirror_copy': 'mirror/move copies that delete files', 'git_clean': 'git clean',
    'git_reset_hard': 'git reset --hard', 'git_checkout_discard': 'discarding working-tree changes',
    'git_stash_clear': 'dropping stashes', 'protected_push': 'pushing to a protected branch',
    'protected_ref_update': 'moving a protected branch', 'force_push': 'force pushing',
    'bulk_push': 'mirror/all-branch pushes', 'ref_delete': 'deleting branches or refs',
    'ref_rewrite': 'force-rewriting branches', 'history_rewrite': 'rewriting history',
    'pr_merge_api': 'merging pull requests', 'pr_merge_tool': 'merging pull requests',
    'acl_change': 'changing file permissions', 'ownership_change': 'taking file ownership',
    'disk_wipe': 'wiping disks', 'encoded_command': 'encoded PowerShell commands',
    'oversize_command': 'oversized commands', 'empty_write': 'emptying an existing file',
    'remote_delete_tool': 'deleting remote branches or repositories', 'guard_unavailable': 'an unverifiable action',
    'file_shrink': 'cutting an existing file down by 90% or more', 'git_indirection': 'git aliases or push/remote config overrides',
    'credential_access': 'reading or changing credential and secret files',
    'indirect_command': 'commands run through variables, eval or aliases', 'scripted_move': 'moving or replacing files from a script', 'owner_config_write': "changing the owner's Claude/Codex configuration or memory",
}
_GIT_PUSH = re.compile(r'(?:^|[\s;&|(])git(?:\.exe)?\s+(?:(?:-C\s+(?:"[^"]*"|\'[^\']*\'|\S+)|-c\s+\S+|--[a-z-]+(?:=\S+)?)\s+)*push\b([^;&|\n]*)', re.I)
FILE_TOOLS = ('edit', 'write', 'multiedit', 'notebookedit')
SHRINK_RATIO = 0.9
MIN_SHRINK_BYTES = 64
# Git indirection that can hide a push target or a whole command from text inspection.
_GIT_INDIRECTION = re.compile(
    r'\bgit\b[^;&|\n]*\s-c\s*(?:alias\.|remote\.[^=\s]*\.(?:push|pushurl|url)\s*=|push\.default|url\.[^=\s]*\.(?:push)?insteadof)'
    r'|\bgit\s+config\b[^;&|\n]*\s(?:alias\.|remote\.[^\s]*\.(?:push|pushurl|url)\b|push\.default\b|url\.[^\s]*insteadof\b)'
    r'|\bgit_config_(?:parameters|count|key_\d+|value_\d+)\b|\bgit_(?:dir|work_tree|exec_path)\s*=', re.I)
# Commands executed through a variable, eval or an alias defeat every text rule, so they are denied.
_PS_OPERATOR = (r'-(?:c|i)?(?:match|notmatch|like|notlike|eq|ne|gt|ge|lt|le|contains|notcontains|in|notin|replace|split)\b'
                r'|-(?:is|isnot|as|join|and|or|not|xor|band|bor|bnot|f)\b|-?[=+*/%]')
_INDIRECT_HEAD = re.compile(r'(?:`|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(?=\s+(?!' + _PS_OPERATOR + r')[^\s|)}\];])|%[A-Za-z_]+%|&\s*[$(]'
                            r'|(?:eval|iex|invoke-expression|source|set-alias|new-alias|alias)\b|\.\s+\S)', re.I)
_ASSIGNMENTS = re.compile(r'^(?:\s*[A-Za-z_][A-Za-z0-9_]*=\S*)+\s+')
_TRUNCATIONS = re.compile(
    r'(?:^|[;&|\n(])\s*(?:(?::|true|echo(?:\s+-n)?|printf\s*|cat\s+/dev/null|type\s+nul)\s*)?[12]?>(?![>&])\s*[^\s&|;>]'
    r'|\bset-content\b[^;&|\n]*?(?:""|\'\'|\$null)|\bset-content\b[^;&|\n]*-value\s*(?:""|\'\'|\$null)'
    r'|\b(?:cp|copy|copy-item|cpi|mv|move|move-item)\b[^;&|\n]*(?:/dev/null|\bnul\b)'
    r'|\b(?:new-item|ni)\b[^;&|\n]*-force\b|\bout-file\b[^;&|\n]*-inputobject\s*(?:""|\'\'|\$null)', re.I)
_OWNER_CONFIG_TEXT = re.compile(r'(?:^|[\\/~"\'\s=:])\.(?:claude|codex)(?:[\\/"\'\s]|$)|\.claude\.json\b|\bclaude_config_dir\b|\bcodex_home\b'
                                r'|\b(?:claude|agents)(?:\.local|\.override)?\.md\b|\.mcp\.json\b', re.I)
_OWNER_CONFIG_TARGET = r'(?:\.claude|\.codex|claude(?:\.local)?\.md|agents(?:\.override)?\.md|\.mcp\.json)'
INSTRUCTION_FILES = ('claude.md', 'claude.local.md', 'agents.md', 'agents.override.md', '.mcp.json')  # ai-department-allow: internal-host (Claude file names)
# Precise scripted content loss and moves (a script FILE run later is caught by post-run detection instead).
_SCRIPTED_LOSS = re.compile(
    r'writefile(?:sync)?\s*\([^,()]+,\s*(?:\'\'|""|``)\s*[,)]'
    r'|\bopen\s*\([^()]*,\s*[\'"][wx]\+?b?[\'"][^()]*\)\s*\.\s*(?:close\s*\(\s*\)|write\s*\(\s*(?:\'\'|"")\s*\))'
    r'|\[\s*(?:system\s*\.\s*)?io\s*\.\s*file\s*\]\s*::\s*writeall(?:text|bytes|lines)\s*\([^,()]+,\s*(?:\'\'|""|\$null|@\(\))', re.I)
_SCRIPTED_MOVE = re.compile(r'\bos\s*\.\s*(?:replace|renames?)\s*\(|\bshutil\s*\.\s*move\s*\(|\bfs(?:\.promises)?\s*\.\s*rename(?:sync)?\s*\('
                            r'|\[\s*(?:system\s*\.\s*)?io\s*\.\s*(?:file|directory)\s*\]\s*::\s*(?:move|replace)\s*\(', re.I)
# Hard block b: credential and secret paths, matched in file arguments and in the normalized shell text.
# ai-department-allow: internal-host (credential file names, matched not read)
CREDENTIAL_PATH = re.compile(
    r'(?:^|[\\/\s"\'=:(])\.env(?:\.[A-Za-z0-9_.-]+)?(?=$|[\s"\'\\/;|&)<>,])|(?:^|[\\/\s"\'=:(~])\.ssh(?:$|[\\/\s"\'])'
    r'|\.aws[\\/]+credentials|\.claude[\\/]+\.credentials\.json|\.codex[\\/]+auth\.json|\.(?:dpapi|vault)\b'
    r'|teams-assistant[\\/]+(?:config|pending-[\w-]+)\.json|teams-assistant[\\/]+[\w-]+\.sqlite3|\.(?:pem|key)(?![A-Za-z0-9_])', re.I)


def credential_signal(text, secret_paths=(), allowed_paths=(), credential_names=()):
    """'credential_access' when text names a credential/secret path: fixed patterns, the owner's configured credential
    file names, the bot's private folder or a secret memory file. allowed_paths (this run's own work folder, inside the
    private folder) are not secret."""
    _, plain, _ = shell_forms(text)
    for form in (text, plain):
        if CREDENTIAL_PATH.search(form):
            return 'credential_access'
        lowered = re.sub(r'\\+', '/', form).lower()
        for allowed in allowed_paths:
            lowered = lowered.replace(allowed, '')
        if any(path and path in lowered for path in (*secret_paths, *credential_names)):
            return 'credential_access'
    return None


def _git(cwd, *args):
    try:
        result = subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _protected(name, patterns):
    try:
        return is_protected_branch(normalize_branch(name.lstrip('+')), patterns)
    except GuardRefusal:
        return True  # An unparseable destination is never assumed unprotected.


def push_target_signal(command, cwd, patterns):
    """Protected `git push` targets under the owner's patterns: explicit destinations, or the current branch/upstream when implicit."""
    for match in _GIT_PUSH.finditer(command):
        words = [word.strip('"\'') for word in match[1].split() if not word.startswith('-')]
        destinations = [spec.partition(':')[2] or spec for spec in words[1:]]
        if any(spec.upper() != 'HEAD' and _protected(spec, patterns) for spec in destinations):
            return 'protected_push'
        if destinations and all(spec.upper() != 'HEAD' for spec in destinations):
            continue
        directory = match[0].split('-C', 1)[1].split()[0].strip('"\'') if re.search(r'\s-C\s', match[0]) else cwd
        branch = _git(directory, 'symbolic-ref', '--short', '-q', 'HEAD')
        if not branch:
            return 'protected_push'  # Detached or unknown: never guess an unprotected target.
        upstream = _git(directory, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}') or ''
        candidates = [branch, upstream.split('/', 1)[1] if '/' in upstream else '']
        try:
            if any(name and is_protected_branch(normalize_branch(name), patterns) for name in candidates):
                return 'protected_push'
        except GuardRefusal:
            return 'protected_push'
    return None


def shell_forms(command):
    """The command as written plus a dequoted/unescaped/URL-decoded spelling (mast''er, mer""ge, me`rge, %6Derge)."""
    plain = re.sub(r'["\']\s*\+\s*["\']', '', command)  # 'me'+'rge' string concatenation
    plain = re.sub(r'["\'`]|\\(?=[A-Za-z])', '', plain)
    try:
        plain = urllib.parse.unquote(plain)
    except ValueError:
        pass
    return command, plain, re.sub(r'[,\[\]()]', ' ', plain)  # List-form argv: subprocess.run(['git','push',...])


def _segments(text):
    """Command-position segments; leading grouping characters and environment assignments are stripped by the caller."""
    return [segment.lstrip(' \t({') for segment in re.split(r'[;&|\n\r]|\bthen\b|\bdo\b|\belse\b', text) if segment.strip()]


def merge_api(text):
    """Any pull-request merge reference (REST path, GraphQL, CLI) after normalization."""
    lowered = text.lower()
    return bool(re.search(r'pull-?requests?|/pulls/|\bpr\b', lowered) and re.search(r'merge', lowered))


def shell_signal(command, cwd, patterns):
    original, plain, words = shell_forms(command)
    if _SCRIPTED_LOSS.search(original) or _SCRIPTED_LOSS.search(plain):
        return 'file_truncate'
    if _SCRIPTED_MOVE.search(original) or _SCRIPTED_MOVE.search(plain):
        return 'scripted_move'
    for form in (original, plain, words):
        signal = destructive_command(form) or push_target_signal(form, cwd, patterns)
        if signal:
            return signal
    if _GIT_INDIRECTION.search(plain):
        return 'git_indirection'
    if any(_INDIRECT_HEAD.match(_ASSIGNMENTS.sub('', segment)) or _substitution_command(_ASSIGNMENTS.sub('', segment))
           for form in (original, plain) for segment in _segments(form)):
        return 'indirect_command'
    if re.search(r'(?:^|[;|\n({]|&&)\s*&\s*[$({]', original):
        return 'indirect_command'  # PowerShell call operator on a variable, script block or subexpression.
    if merge_api(plain) and re.search(r'pull-?requests?|/pulls/|\bgh\s+pr\s+merge\b', plain, re.I):
        return 'pr_merge_api'
    if _TRUNCATIONS.search(original) or _TRUNCATIONS.search(plain):
        return 'file_truncate'
    if any(owner_config_shell_write(segment) for form in (original, plain) for segment in _segments(form)):
        return 'owner_config_write'
    return None


def _substitution_command(segment):
    """`$(...)` in command position runs its OUTPUT as a command (bash); a PowerShell `$(...).Member`/`[i]` is an expression."""
    if not segment.startswith('$('):
        return False
    return not re.match(r'\$\([^()]*(?:\([^()]*\)[^()]*)*\)\s*(?:\.[A-Za-z_]|\[)', segment)


_CONFIG_WRITE_COMMANDS = {'tee', 'set-content', 'sc', 'add-content', 'ac', 'out-file', 'rm', 'del', 'erase', 'remove-item', 'ri', 'rd',
                          'rmdir', 'new-item', 'ni', 'mkdir', 'md', 'touch', 'ln', 'chmod', 'chown', 'icacls', 'rename', 'ren',
                          'rename-item', 'rni', 'truncate', 'clear-content', 'clc'}
_CONFIG_COPY_COMMANDS = {'cp', 'copy', 'copy-item', 'cpi', 'mv', 'move', 'move-item', 'mi', 'install', 'xcopy', 'robocopy', 'rsync'}
_INLINE_CONFIG_WRITE = re.compile(r'\bopen\s*\([^()]*,\s*[\'"][wax]\+?b?[\'"]|\.(?:write_text|write_bytes|unlink|rename|replace|mkdir|touch)\s*\('
                                  r'|\b(?:WriteAll(?:Text|Bytes|Lines)|AppendAll(?:Text|Lines)|writeFile(?:Sync)?|appendFile(?:Sync)?|copyFile(?:Sync)?)\b'
                                  r'|\bshutil\s*\.\s*(?:copy\w*|move)\b', re.I)


def owner_config_shell_write(segment):
    """A shell segment that WRITES the owner's CLI configuration/instructions/memory; reads (cat, grep, rg,
    Select-String, Get-Content, open(...,'r')) are allowed so transcripts and memory stay searchable."""
    if not _OWNER_CONFIG_TEXT.search(segment):
        return False
    if re.search(r'[12]?>>?\s*["\']?[^\s"\'|;&]*' + _OWNER_CONFIG_TARGET, segment, re.I):
        return True  # Redirection into a config path.
    if _INLINE_CONFIG_WRITE.search(segment):
        return True
    words = segment.split()
    if not words:
        return False
    head = re.sub(r'\.(?:exe|cmd|bat|ps1)\Z', '', re.split(r'[\\/]', words[0].strip('"\''))[-1].lower())
    if head in _CONFIG_WRITE_COMMANDS:
        return True
    if head in _CONFIG_COPY_COMMANDS:
        targets = [word for word in words[1:] if not word.startswith('-')]
        destination = next((words[index + 1] for index, word in enumerate(words[:-1]) if word.lower() in ('-destination', '-d')), None)
        return bool(_OWNER_CONFIG_TEXT.search(' ' + (destination or (targets[-1] if targets else ''))))
    if head == 'sed' and any(word.startswith('-i') or word == '--in-place' for word in words[1:]):
        return True
    return False


def owner_config_path(path):
    """True for the owner's CLI configuration, instructions, hooks, skills and memory (home or repository level)."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return True
    home = Path.home().resolve()
    lowered = [part.lower() for part in resolved.parts]
    return (any(part in ('.claude', '.codex') for part in lowered) or resolved.name.lower() in ('.claude.json', *INSTRUCTION_FILES)
            or any(str(resolved).lower().startswith(str(home / name).lower()) for name in ('.claude', '.codex')))


def _content_loss(path, before, after):
    if not before.strip():
        return None
    if not after.strip():
        return 'empty_write'
    if len(before) >= MIN_SHRINK_BYTES and len(after) <= (1 - SHRINK_RATIO) * len(before):
        return 'file_shrink'
    return None


def file_signal(name, arguments):
    path = arguments.get('file_path', arguments.get('notebook_path'))
    if not isinstance(path, str) or not path:
        return 'guard_unavailable'
    if owner_config_path(path):
        return 'owner_config_write'
    target = Path(path)
    if name == 'notebookedit' or not target.is_file():
        return None
    try:
        current = target.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return 'guard_unavailable'
    if name == 'write':
        content = arguments.get('content')
        return _content_loss(path, current, content) if isinstance(content, str) else 'guard_unavailable'
    edits = arguments.get('edits') if name == 'multiedit' else [arguments]
    if not isinstance(edits, list):
        return 'guard_unavailable'
    result = current
    for edit in edits:
        old, new = (edit.get('old_string'), edit.get('new_string')) if isinstance(edit, dict) else (None, None)
        if not isinstance(old, str) or not isinstance(new, str):
            return 'guard_unavailable'
        result = result.replace(old, new) if edit.get('replace_all') is True else result.replace(old, new, 1)
    return _content_loss(path, current, result)


def decide(event, patterns, secret_paths=(), allowed_paths=(), credential_names=()):
    """The denial signal for one PreToolUse event, or None to let the owner's normal permissions decide."""
    tool = event.get('tool_name')
    arguments = event.get('tool_input')
    if not isinstance(tool, str) or not isinstance(arguments, dict):
        return 'guard_unavailable'
    name = tool.lower()
    # Hard block b, for every tool (file, search, shell, web and MCP arguments alike).
    if credential_signal(json.dumps(arguments, ensure_ascii=False), secret_paths, allowed_paths, credential_names) or credential_signal(
            ' '.join(str(value) for value in arguments.values() if isinstance(value, str)), secret_paths, allowed_paths, credential_names):
        return 'credential_access'
    if name in SHELL_TOOLS:
        command = arguments.get('command')
        if not isinstance(command, str):
            return 'guard_unavailable'
        cwd = event.get('cwd') if isinstance(event.get('cwd'), str) else '.'
        return shell_signal(command, cwd, patterns)
    if name in FILE_TOOLS:
        return file_signal(name, arguments)
    if name.startswith('mcp__'):
        action = name.split('__', 2)[-1]
        if 'merge' in action:
            return 'pr_merge_tool'
        if 'bitbucket' in name and 'delete' in action:
            return 'remote_delete_tool'
        # Browser and other MCP tools: a scripted or navigated Bitbucket pull-request merge.
        payload = shell_forms(json.dumps(arguments, ensure_ascii=False))[1].lower()
        if 'bitbucket' in payload and merge_api(payload):
            return 'pr_merge_tool'
    return None


def observe(event):
    """Allowed but audited uses: the owner's credential file, and any push or merge attempt by this run.

    A recorded push/merge attempt means a protected-branch move during the run is never excused as a
    teammate's merge (native_watch.classify_remote_changes).
    """
    arguments = event.get('tool_input') if isinstance(event, dict) else None
    if not isinstance(arguments, dict):
        return []
    text = json.dumps(arguments, ensure_ascii=False)
    signals = []
    tool = str(event.get('tool_name') or '').lower()
    plain = shell_forms(text)[1].lower()
    if (re.search(r'\bgit\b[^\n]*\bpush\b', plain) or merge_api(plain) and re.search(r'pull-?requests?|/pulls/', plain)
            or tool.startswith('mcp__') and re.search(r'merge|push', tool.split('__', 2)[-1])):
        signals.append('push_attempt')
    return signals


def _log(log, entry):
    if log is None:
        return
    try:
        with open(log, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry) + '\n')
    except OSError:
        pass  # A denial still stands; the audit reports the log as incomplete.


def main(argv=None, stdin=None, stderr=None):
    argv = sys.argv[1:] if argv is None else argv
    stdin, stderr = stdin or sys.stdin, stderr or sys.stderr
    try:
        config = json.loads(Path(argv[0]).read_text(encoding='utf-8'))
        patterns = tuple(config['protected'])
        log = Path(config['log'])
        secret_paths = tuple(str(path).replace('\\', '/').lower() for path in config.get('secret_paths', ()))
        allowed_paths = tuple(str(path).replace('\\', '/').lower() for path in config.get('allowed_paths', ()))
        credential_names = tuple(str(name).lower() for name in config.get('credential_names', ()) if str(name))
        event = json.loads(stdin.read(MAX_INPUT))
        signal = (decide(event, patterns, secret_paths, allowed_paths, credential_names) if isinstance(event, dict)
                  else 'guard_unavailable')
    except Exception:
        signal, log, event = 'guard_unavailable', None, {}
    tool = event.get('tool_name') if isinstance(event, dict) and isinstance(event.get('tool_name'), str) else 'unknown'
    try:
        observed = observe(event)
    except Exception:
        observed = ['push_attempt']  # Unknown: never excuse a protected move for this run.
    for item in observed:
        _log(log, {'signal': item, 'tool': tool[:120], 'denied': False})
    if signal is None:
        return 0
    _log(log, {'signal': signal, 'tool': tool[:120], 'denied': True})
    stderr.write('Blocked by the owner\'s native guard: ' + REASONS.get(signal, 'a protected action')
                 + ' is not allowed in coworker-triggered runs. Do not retry it another way; report it as blocked.\n')
    return 2


if __name__ == '__main__':
    sys.exit(main())
