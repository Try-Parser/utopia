"""Pure guard rules for coworker-triggered native work; no files, network or processes.

The trusted delivery broker calls these before it pushes, opens or merges a pull
request, comments on Jira or starts Jenkins. Every refusal is a GuardRefusal with
fixed, non-secret text. destructive_command is an audit/hook signal only: shells
have unbounded spellings, so the OS boundary and the broker remain the controls.
"""
from fnmatch import fnmatchcase
import json
import re
import unicodedata
from urllib.parse import quote, urlsplit


PROTECTED_FLOOR = ('master', 'main')
DELIVERY_KINDS = {
    'git_push': ('repository', 'branch', 'base'),
    'pr_create': ('repository', 'source', 'destination', 'title'),
    'pr_merge': ('repository', 'pr_id', 'destination'),
    'jira_comment': ('issue_key', 'body'),
    'jenkins_build': ('job', 'params'),
}
MAX_BODY_CHARS = 8000
RENAME_MIN_SIMILARITY = 90
_MAX_DIFF_CHARS = 4_000_000
_MAX_COMMAND_CHARS = 100_000
_BRANCH_FORBIDDEN = re.compile(r'[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(?:/|\Z)')
_AMBIGUOUS_PREFIX = re.compile(r'(?:refs|heads|tags|remotes)/', re.I)
_PATTERN_TEXT = re.compile(r'[A-Za-z0-9._/*?\[\]!-]{1,200}\Z')
_REPOSITORY = re.compile(r'(?:[a-z0-9][a-z0-9_.-]{0,62}/)?[a-z0-9][a-z0-9_.-]{0,62}\Z')
_ISSUE_KEY = re.compile(r'([A-Z][A-Z0-9_]{1,9})-[1-9][0-9]{0,6}\Z')
_PROJECT_KEY = re.compile(r'[A-Z][A-Z0-9_]{1,9}\Z', re.I)
_JENKINS_JOB = re.compile(r'[A-Za-z0-9_.-]{1,100}(?:/[A-Za-z0-9_.-]{1,100}){0,5}\Z')
_JENKINS_PARAM = re.compile(r'[A-Za-z_][A-Za-z0-9_.-]{0,63}\Z')
_OBJECT_NAME = re.compile(r'[0-9a-f]{7,64}\Z')
_STATUS = re.compile(r'([ACDMRTUXB])([0-9]{0,3})\Z')


class GuardRefusal(ValueError):
    """Fixed refusal text that is safe to show the requester and to audit."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def protected_patterns(preferences):
    """Floor branches plus the owner's extra fnmatch patterns, lower-cased and deduplicated."""
    if preferences is not None and not isinstance(preferences, dict):
        raise GuardRefusal('Protected branch preferences are invalid.')
    configured = (preferences or {}).get('native_protected_branches') or ()
    if not isinstance(configured, (list, tuple)):
        raise GuardRefusal('Protected branch preferences are invalid.')
    patterns = []
    for pattern in configured:
        if not isinstance(pattern, str) or not _PATTERN_TEXT.fullmatch(pattern.strip()):
            raise GuardRefusal('Protected branch preferences are invalid.')
        pattern = pattern.strip().lower()
        patterns.append(pattern[len('refs/heads/'):] if pattern.startswith('refs/heads/') else pattern)
    return tuple(dict.fromkeys((*PROTECTED_FLOOR, *patterns)))


def normalize_branch(name):
    """Return a short branch name that obeys git check-ref-format --branch and is unambiguous in a refspec.

    Stricter than git: ASCII only, no leading '+', and no refs/, heads/, tags/ or remotes/ prefix
    after one refs/heads/ is stripped, because git push DWIM can resolve those onto other refs.
    """
    if not isinstance(name, str):
        raise GuardRefusal('Branch name must be text.')
    branch = name[len('refs/heads/'):] if name.startswith('refs/heads/') else name
    if (not branch or len(branch) > 200 or not branch.isascii() or _BRANCH_FORBIDDEN.search(branch)
            or branch.startswith(('-', '+', '.', '/')) or branch.endswith(('/', '.')) or branch in ('@', 'HEAD')
            or _AMBIGUOUS_PREFIX.match(branch)):
        raise GuardRefusal('Branch name is not a valid git branch.')
    return branch


def is_protected_branch(name, patterns=()):
    """Whole-name, case-insensitive match against the floor and any extra patterns."""
    branch = normalize_branch(name).lower()
    return any(fnmatchcase(branch, pattern.lower()) for pattern in (*PROTECTED_FLOOR, *patterns))


def parse_push_refspec(spec):
    """Parse one non-forcing, non-deleting `src[:dst]` push refspec into normalized names."""
    if not isinstance(spec, str) or not spec:
        raise GuardRefusal('Push refspec must be text.')
    if spec.startswith('-'):
        raise GuardRefusal('Push options such as mirror, all or tags are not allowed.')
    if spec.startswith('+'):
        raise GuardRefusal('Force pushes are not allowed.')
    if spec.startswith(':'):
        raise GuardRefusal('Branch deletion pushes are not allowed.')
    if re.search(r'\s', spec) or spec.count(':') > 1:
        raise GuardRefusal('Exactly one push refspec is allowed.')
    if '*' in spec or re.search(r'(?:^|:)refs/tags/', spec):
        raise GuardRefusal('Push options such as mirror, all or tags are not allowed.')
    source, _, destination = spec.partition(':')
    if source == 'HEAD' or _OBJECT_NAME.fullmatch(source):
        if not destination:
            raise GuardRefusal('Push refspec must name a destination branch.')
    else:
        source = normalize_branch(source)
    return {'src': source, 'dst': normalize_branch(destination or source), 'force': False, 'delete': False}


def _diff_records(name_status):
    """Yield (status, score, paths) from `git diff --name-status -M` text, -z or line form."""
    if '\0' in name_status:
        tokens = name_status.split('\0')
        if tokens and tokens[-1] == '':
            tokens.pop()
        index = 0
        while index < len(tokens):
            status = _STATUS.fullmatch(tokens[index])
            width = 2 if status and status[1] in 'RC' else 1
            paths = tokens[index + 1:index + 1 + width]
            if not status or len(paths) != width or not all(paths):
                raise GuardRefusal('Commit diff could not be verified.')
            yield status[1], status[2], paths
            index += 1 + width
        return
    for line in name_status.splitlines():
        if not line.strip():
            continue
        fields = line.split('\t')
        status = _STATUS.fullmatch(fields[0])
        width = 2 if status and status[1] in 'RC' else 1
        if not status or len(fields) != 1 + width or not all(fields[1:]):
            raise GuardRefusal('Commit diff could not be verified.')
        yield status[1], status[2], fields[1:]


def _numstat_sizes(numstat):
    """Map path -> (before_bytes, after_bytes) from sized rows; 3-column git rows are unsized."""
    sizes = {}
    for line in numstat.splitlines():
        if not line.strip():
            continue
        fields = line.split('\t')
        sized = len(fields) >= 5 and fields[2].isdigit() and fields[3].isdigit()
        path = '\t'.join(fields[4 if sized else 2:])
        if len(fields) < 3 or not path or not all(value == '-' or value.isdigit() for value in fields[:2]):
            raise GuardRefusal('Commit diff could not be verified.')
        if sized:
            sizes[path] = (int(fields[2]), int(fields[3]))
    return sizes


def commit_deletion_findings(name_status, numstat, *, shrink_ratio=0.9):
    """Report deleted, low-similarity renamed, emptied, shrunk or unverifiable pre-existing files.

    name_status: `git diff --name-status -M [-z] <base> <head>` output.
    numstat: one row per modified path, `added<TAB>deleted<TAB>before_bytes<TAB>after_bytes<TAB>path`
    (git --numstat columns plus `git cat-file -s` sizes of the base and head blobs; '-' marks binary
    line counts). A plain 3-column git numstat row, or no row, leaves a modified file unverified.
    An empty list means no pre-existing file loses its content.
    """
    if not isinstance(name_status, str) or not isinstance(numstat, str):
        raise GuardRefusal('Commit diff must be text.')
    if len(name_status) + len(numstat) > _MAX_DIFF_CHARS:
        raise GuardRefusal('Commit diff is too large to verify.')
    if isinstance(shrink_ratio, bool) or not isinstance(shrink_ratio, (int, float)) or not 0 < shrink_ratio <= 1:
        raise GuardRefusal('Shrink ratio must be greater than 0 and at most 1.')
    sizes, findings = _numstat_sizes(numstat), []
    for status, score, paths in _diff_records(name_status):
        if status == 'D':
            findings.append({'path': paths[0], 'kind': 'deleted'})
        elif status == 'R' and int(score or 0) < RENAME_MIN_SIMILARITY:
            findings.append({'path': paths[0], 'kind': 'deleted', 'renamed_to': paths[1], 'similarity': int(score or 0)})
        elif status == 'T':
            findings.append({'path': paths[0], 'kind': 'type_changed'})
        elif status in 'UXB':
            findings.append({'path': paths[0], 'kind': 'unverified'})
        elif status == 'M':
            if paths[0] not in sizes:
                findings.append({'path': paths[0], 'kind': 'unverified'})
                continue
            before, after = sizes[paths[0]]
            if before and not after:
                findings.append({'path': paths[0], 'kind': 'emptied', 'before_bytes': before, 'after_bytes': 0})
            elif before and (before - after) / before >= shrink_ratio:
                findings.append({'path': paths[0], 'kind': 'shrunk', 'before_bytes': before, 'after_bytes': after})
    return findings


_SEGMENT_SPLIT = re.compile(r'\$\(|[;&|\n\r(){}`]')
_QUOTED = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=\S*')
_SUDO_VALUE_FLAGS = {'-u', '-g', '-C', '-h', '-p', '-r', '-t', '-U'}
_WRAPPERS = {'sudo', 'doas', 'nohup', 'time', 'exec', 'command', 'builtin', 'call', 'nice', 'busybox', 'wsl', 'env'}
_SHELLS = {'bash', 'sh', 'zsh', 'dash', 'ksh', 'powershell', 'pwsh'}
_DELETE_COMMANDS = {'rm', 'rmdir', 'rd', 'del', 'erase', 'unlink', 'ri', 'shred', 'srm', 'remove-item', 'rimraf', 'trash', 'trash-put'}
_TRUNCATE_COMMANDS = {'truncate', 'clear-content', 'clc'}
_ACL_COMMANDS = {'cacls', 'xcacls', 'set-acl'}
_ICACLS_WRITE = ('/grant', '/deny', '/remove', '/reset', '/setowner', '/inheritance', '/setintegritylevel', '/restore')
_XARGS_VALUE_FLAGS = {'-I', '-i', '-n', '-P', '-d', '-L', '-l', '-s', '-E', '-e', '-a'}
_GIT_VALUE_OPTIONS = {'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env'}
_TEXT_SIGNALS = (
    ('encoded_command', re.compile(r'\b(?:powershell|pwsh)(?:\.exe)?\b.*?(?:^|\s)[-/](?:e|ec|en[a-z]*)(?=\s|:|\Z)|frombase64string', re.I | re.S)),
    ('pr_merge_api', re.compile(r'/pull-?requests/[0-9]+/merge\b|/pulls/[0-9]+/merge\b', re.I)),
    ('scripted_delete', re.compile(
        r'\bshutil\s*\.\s*rmtree\b|\bos\s*\.\s*(?:remove|unlink|rmdir|removedirs|truncate)\b|\.\s*(?:unlink|rmdir|rm|rmSync|rmdirSync|unlinkSync|truncateSync)\s*\('
        r'|\bfs(?:\.promises)?\s*\.\s*(?:rm|rmSync|rmdir|rmdirSync|unlink|unlinkSync|truncate|truncateSync)\b'
        r'|\[\s*(?:system\s*\.\s*)?io\s*\.\s*(?:file|directory|fileinfo|directoryinfo)\s*\]\s*::\s*delete\b'
        r'|\$[a-z_][a-z0-9_]*\s*\.\s*delete\s*\(\s*\)|\.\s*delete(?:file|folder)\s*\(|\bsend2trash\b|\brimraf\b'
        r'|\bremove-item\b|[\\/](?:rm|rmdir|unlink|shred)\.exe\b', re.I)),
)


def _command_words(segment):
    """Strip launchers (sudo, xargs, cmd /c, shell -c, env assignments) and return the command words."""
    words = segment.split()
    for _ in range(12):
        if not words:
            return []
        head = re.split(r'[\\/]', words[0].lstrip('@&'))[-1].lower()
        head = re.sub(r'\.(?:exe|cmd|bat|com)\Z', '', head)
        if head in _WRAPPERS or _ASSIGNMENT.fullmatch(words[0]):
            words = words[1:]
            while words and (words[0].startswith('-') or _ASSIGNMENT.fullmatch(words[0])):
                words = words[2:] if head in ('sudo', 'doas') and words[0] in _SUDO_VALUE_FLAGS else words[1:]
        elif head == 'xargs':
            words = words[1:]
            while words and words[0].startswith('-'):
                words = words[2:] if words[0] in _XARGS_VALUE_FLAGS else words[1:]
        elif head in ('cmd', 'start'):
            words = words[1:]
            while words and words[0].startswith('/'):
                words = words[1:]
        elif head in _SHELLS:
            words = words[1:]
            while words and words[0].startswith('-'):
                words = words[1:]
        elif head in ('-exec', '-execdir', '-ok', '-okdir'):
            words = words[1:]
        else:
            return [head, *words[1:]]
    return []


def _push_signal(arguments):
    positional = []
    for argument in arguments:
        lowered = argument.lower()
        if lowered in ('--force', '--force-with-lease', '--force-if-includes') or lowered.startswith('--force-with-lease='):
            return 'force_push'
        if lowered in ('--mirror', '--all', '--branches', '--tags'):
            return 'bulk_push'
        if lowered in ('--delete', '--prune'):
            return 'ref_delete'
        if re.fullmatch(r'-[a-z46]+', argument):
            if 'f' in argument:
                return 'force_push'
            if 'd' in argument:
                return 'ref_delete'
        elif not argument.startswith('-'):
            positional.append(argument)
    for spec in positional[1:]:
        if spec.startswith('+'):
            return 'force_push'
        if spec.startswith(':'):
            return 'ref_delete'
        try:
            if is_protected_branch(spec.partition(':')[2] or spec):
                return 'protected_push'
        except GuardRefusal:
            if '*' in spec:
                return 'bulk_push'
    return None


def _git_signal(arguments):
    index = 0
    while index < len(arguments) and arguments[index].startswith('-'):
        index += 2 if arguments[index] in _GIT_VALUE_OPTIONS else 1
    if index >= len(arguments):
        return None
    subcommand, rest = arguments[index].lower(), arguments[index + 1:]
    lowered = [argument.lower() for argument in rest]
    short = ''.join(argument[1:] for argument in rest if re.fullmatch(r'-[A-Za-z]+', argument))
    if subcommand == 'clean' and '--dry-run' not in lowered and 'n' not in short:
        return 'git_clean'
    if subcommand == 'reset' and '--hard' in lowered:
        return 'git_reset_hard'
    if subcommand == 'checkout' and ('--' in rest or '.' in rest or 'f' in short or '--force' in lowered):
        return 'git_checkout_discard'
    if subcommand == 'restore' and ('--staged' not in lowered or '--worktree' in lowered or 'W' in short):
        return 'git_checkout_discard'
    if subcommand == 'stash' and lowered[:1] in (['clear'], ['drop']):
        return 'git_stash_clear'
    if subcommand == 'rm' or (subcommand == 'worktree' and lowered[:1] == ['remove']):
        return 'file_delete'
    if subcommand == 'update-ref':
        if 'd' in short or '--stdin' in lowered:
            return 'ref_delete' if 'd' in short else 'protected_ref_update'
        for argument in rest:
            try:
                if argument.startswith('refs/heads/') and is_protected_branch(argument):
                    return 'protected_ref_update'
            except GuardRefusal:
                continue
        return None
    if subcommand == 'branch':
        if '--delete' in lowered or 'd' in short.lower():
            return 'ref_delete'
        if '--force' in lowered or 'f' in short or 'M' in short or 'C' in short:
            return 'ref_rewrite'
    if subcommand in ('filter-branch', 'filter-repo') or (subcommand == 'reflog' and lowered[:1] in (['expire'], ['delete'])) \
            or (subcommand == 'gc' and any(argument.startswith('--prune') for argument in lowered)):
        return 'history_rewrite'
    if subcommand == 'push':
        return _push_signal(rest)
    return None


def _segment_signal(words):
    command, arguments = words[0], words[1:]
    lowered = [argument.lower() for argument in arguments]
    if command in _DELETE_COMMANDS:
        return 'file_delete'
    if command in _TRUNCATE_COMMANDS or (command == 'type' and lowered[:1] == ['nul'] and '>' in ''.join(arguments)) \
            or (command == 'copy' and 'nul' in lowered):
        return 'file_truncate'
    if command == 'find' and ('-delete' in lowered or any(
            lowered[index] in ('-exec', '-execdir', '-ok', '-okdir') and index + 1 < len(lowered)
            and re.split(r'[\\/]', lowered[index + 1])[-1] in _DELETE_COMMANDS for index in range(len(lowered)))):
        return 'find_delete'
    if command == 'robocopy' and any(argument in ('/mir', '/purge', '/mov', '/move') for argument in lowered):
        return 'mirror_copy'
    if command in _ACL_COMMANDS or (command == 'icacls' and any(argument.startswith(_ICACLS_WRITE) for argument in lowered)):
        return 'acl_change'
    if command == 'takeown':
        return 'ownership_change'
    if command in ('format', 'diskpart', 'mkfs') or command.startswith('mkfs.') or (command == 'cipher' and any(argument.startswith('/w') for argument in lowered)):
        return 'disk_wipe'
    if command == 'git':
        return _git_signal(arguments)
    return None


def destructive_command(command):
    """Return a fixed signal id when a shell command looks destructive, otherwise None (audit only)."""
    if not isinstance(command, str):
        raise GuardRefusal('Command must be text.')
    if len(command) > _MAX_COMMAND_CHARS:
        return 'oversize_command'
    for signal, pattern in _TEXT_SIGNALS[:2]:
        if pattern.search(command):
            return signal
    quoted = (first or second for first, second in _QUOTED.findall(command))
    for segment in (*_SEGMENT_SPLIT.split(re.sub(r'["\']', ' ', command)),
                    *(part for text in quoted for part in _SEGMENT_SPLIT.split(text))):
        words = _command_words(segment)
        signal = _segment_signal(words) if words else None
        if signal:
            return signal
    signal, pattern = _TEXT_SIGNALS[2]
    return signal if pattern.search(command) else None


def _allowlist(preferences, key, pattern):
    values = preferences.get(key, ())
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)) \
            or not all(isinstance(value, str) and pattern.fullmatch(value) for value in values):
        raise GuardRefusal('Delivery preferences are invalid.')
    return tuple(values)


def _repository(value):
    if not isinstance(value, str) or '..' in value or not _REPOSITORY.fullmatch(value.lower()):
        raise GuardRefusal('Repository must be a Bitbucket repository slug.')
    return value.lower()


def _unprotected(value, patterns, label):
    branch = normalize_branch(value)
    if is_protected_branch(branch, patterns):
        raise GuardRefusal(f'Delivery into protected branch is not allowed ({label}).')
    return branch


def _title(value):
    if not isinstance(value, str) or not value.strip() or re.search(r'[\x00-\x1f\x7f]', value):
        raise GuardRefusal('Pull request title must be one line of text.')
    if len(value) > 255:
        raise GuardRefusal('Delivery text is too long.')
    return value.strip()


def _body(value):
    if not isinstance(value, str) or not value.strip() or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', value):
        raise GuardRefusal('Jira comment must be text.')
    if len(value) > MAX_BODY_CHARS:
        raise GuardRefusal('Delivery text is too long.')
    return value.strip()


def _jenkins_params(value):
    if not isinstance(value, dict) or len(value) > 50:
        raise GuardRefusal('Jenkins parameters must be a small mapping of names to values.')
    params = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _JENKINS_PARAM.fullmatch(key) \
                or not isinstance(item, (str, int, bool)):
            raise GuardRefusal('Jenkins parameters must be a small mapping of names to values.')
        if isinstance(item, str):
            from .jenkins_parameters import parameter_text
            try:
                parameter_text(item, MAX_BODY_CHARS, multiline=True)
            except ValueError:
                # Size retains its existing envelope diagnostic below.
                if len(item) <= MAX_BODY_CHARS:
                    raise GuardRefusal('Jenkins parameters must be a small mapping of names to values.') from None
        params[key] = ('true' if item else 'false') if isinstance(item, bool) else str(item)
    if len(json.dumps(params)) > MAX_BODY_CHARS:
        raise GuardRefusal('Delivery text is too long.')
    return params


def validate_delivery(request, preferences):
    """Validate one structured delivery the brain requested (shape, sizes, protected targets); return it normalized."""
    if not isinstance(request, dict):
        raise GuardRefusal('Delivery request must be an object.')
    kind = request.get('kind')
    if not isinstance(kind, str) or kind not in DELIVERY_KINDS:
        raise GuardRefusal('Unknown delivery kind.')
    if set(request) != {'kind', *DELIVERY_KINDS[kind]}:
        raise GuardRefusal('Delivery request has missing or unsupported fields.')
    if preferences is not None and not isinstance(preferences, dict):
        raise GuardRefusal('Delivery preferences are invalid.')
    preferences = preferences or {}
    patterns = protected_patterns(preferences)
    if kind == 'git_push':
        return {'kind': kind, 'repository': _repository(request['repository']),
                'branch': _unprotected(request['branch'], patterns, 'branch'), 'base': normalize_branch(request['base'])}
    if kind == 'pr_create':
        result = {'kind': kind, 'repository': _repository(request['repository']), 'source': normalize_branch(request['source']),
                  'destination': _unprotected(request['destination'], patterns, 'destination'), 'title': _title(request['title'])}
        if result['source'].lower() == result['destination'].lower():
            raise GuardRefusal('Pull request source and destination must differ.')
        return result
    if kind == 'pr_merge':
        pr_id = request['pr_id']
        if isinstance(pr_id, bool) or not isinstance(pr_id, int) or not 0 < pr_id < 10 ** 9:
            raise GuardRefusal('Pull request id must be a positive integer.')
        return {'kind': kind, 'repository': _repository(request['repository']), 'pr_id': pr_id,
                'destination': _unprotected(request['destination'], patterns, 'destination')}
    if kind == 'jira_comment':
        key = request['issue_key'].strip().upper() if isinstance(request['issue_key'], str) else ''
        match = _ISSUE_KEY.fullmatch(key)
        if not match:
            raise GuardRefusal('Jira issue key is invalid.')
        projects = {project.upper() for project in _allowlist(preferences, 'native_jira_projects', _PROJECT_KEY)}
        if projects and match[1] not in projects:
            raise GuardRefusal('Jira project is not allowed for native delivery.')
        return {'kind': kind, 'issue_key': key, 'body': _body(request['body'])}
    job = request['job']
    if not isinstance(job, str) or '..' in job or not _JENKINS_JOB.fullmatch(job):
        raise GuardRefusal('Jenkins job name is invalid.')
    jobs = _allowlist(preferences, 'native_jenkins_jobs', _JENKINS_JOB)
    # An explicit owner scope narrows builds. Otherwise the named job's current
    # account permission, buildability and parameter metadata are authoritative.
    if jobs and job not in jobs:
        raise GuardRefusal('Jenkins job is not allowed for native delivery.')
    return {'kind': kind, 'job': job, 'params': _jenkins_params(request['params'])}


def _sender(name):
    text = unicodedata.normalize('NFKC', name if isinstance(name, str) else '')[:2000]
    text = re.sub(r'<[^>]*>', ' ', text)
    text = ''.join(' ' if unicodedata.category(character)[0] in 'CZ' else character for character in text)
    text = re.sub(r'@\S*|\b[a-z][a-z0-9+.-]*://\S*', ' ', text, flags=re.I)
    text = re.sub(r'[*_`~#>\[\](){}|\\<!=]', '', text)
    text = re.sub(r'\s+', ' ', text).strip()[:80].strip()
    return text or 'a Teams user'


def attribution(sender_name, message_url):
    """`Requested by <name> via Teams (<https link>)` with a sanitized one-line name of at most 80 chars."""
    line = f'Requested by {_sender(sender_name)} via Teams'
    if message_url is None or message_url == '':
        return line
    if not isinstance(message_url, str) or len(message_url) > 2000 or re.search(r'[\x00-\x20\x7f]', message_url):
        raise GuardRefusal('Teams message link must be an https URL.')
    try:
        parts = urlsplit(message_url)
        hostname = parts.hostname
    except ValueError:
        raise GuardRefusal('Teams message link must be an https URL.') from None
    if parts.scheme.lower() != 'https' or not hostname or '@' in parts.netloc or not message_url.isascii():
        raise GuardRefusal('Teams message link must be an https URL.')
    return f"{line} ({quote(message_url, safe=':/?#[]@!$&+,;=%-._~')})"
