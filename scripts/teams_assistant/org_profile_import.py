"""Import an organization profile file that the team owner shares with coworkers.

A profile file holds only the organization values listed in the README's organization profile table: keys of
the atlassian, jenkins, connections and organization sections and reply_behavior.native_watched_repositories.
It never carries credentials; it may name the local files that hold them. The team owner's personal settings
(organization.owner, atlassian.owner_account_ids, atlassian.env_file) are never imported: they decide whose files
are protected, whose moves count as the owner's and which file holds the owner's Atlassian token, so they are
skipped and listed as not imported. Import refuses any other key and any value that looks like a password or
token, refuses values nested deeper than MAX_NESTING, validates the merged configuration with the same rules the
worker's load_config uses, lists every value it adds or replaces, and writes only the listed values, only if the
saved settings are still the ones that were read. Every refusal names no internal key and ends with
"Nothing was imported."
"""
from dataclasses import dataclass
import json
from pathlib import Path
import stat

from . import org_profile
from .behavior import reply_behavior
from .behavior_settings import behavior_revision
from .behavior_updates import atomic_write_config, config_edit_lock, read_config_snapshot
from .privacy import contains_sensitive_material


MAX_PROFILE_BYTES = 64 * 1024
NOTHING_IMPORTED = 'Nothing was imported.'
# Each profile key with the plain label the review shows; a label is never derived from the key name.
LABELS = {
    'atlassian': {'base_url': 'Jira site address', 'projects': 'Jira projects', 'spaces': 'Confluence spaces',
                  'bitbucket_workspace': 'Bitbucket workspace',
                  'default_team_id': 'Default Jira team', 'new_ticket_mentions': 'People tagged on new tickets',
                  'fields': 'Jira custom fields', 'workflow_rule_memories': 'Saved workflow rules'},
    'jenkins': {'url': 'Jenkins address'},
    'connections': {'oauth_servers': 'Sign-in servers', 'bot_aliases': 'Bot names'},
    'organization': {'product_name': 'Product name', 'hosts': 'Console and sign-in hosts',
                     'environments': 'Environments', 'accounts': 'Account kinds',
                     'memory': 'Pinned sign-in procedures', 'work_collection': 'Work collection folder',
                     'consent': 'Sign-in consent page'},
    'reply_behavior': {'native_watched_repositories': 'Watched repositories'},
}
PROFILE_KEYS = {section: tuple(keys) for section, keys in LABELS.items()}
# The team owner's own settings: skipped on import, never written into a coworker's settings.
PERSONAL = {'atlassian': {'owner_account_ids': "The team owner's Atlassian accounts",
                          'env_file': "The team owner's Atlassian credential file"},
            'organization': {'owner': "The team owner's names and credential files"}}
GROUPS = {'atlassian': 'Jira, Confluence and Bitbucket', 'jenkins': 'Jenkins', 'connections': 'Sign-in connections',
          'organization': 'Organization details', 'reply_behavior': 'Watched repositories'}
CREDENTIAL_NOTE = 'Credentials are never imported. The profile only names the files that hold them.'
NOT_A_PROFILE = 'That file is not an organization profile. Ask the team owner for the profile file.'
# A real profile nests 5 levels; deeper values are refused so the review text never recurses without bound.
MAX_NESTING = 8
# Values the review names by label only: Jira account ids and team ids mean nothing to a person reading the list.
HIDDEN_PARTS = ('account_id',)
LABEL_ONLY = (LABELS['atlassian']['default_team_id'],)


class ProfileImportError(ValueError):
    """The profile cannot be imported; the message says why and never repeats a value or a key name."""


def _refusal(message):
    return ProfileImportError(f'{message} {NOTHING_IMPORTED}')


@dataclass(frozen=True)
class ImportPlan:
    candidate: dict          # the full configuration to write
    expected_bytes: bytes | None
    groups: tuple            # plain group names the profile sets
    replaced: tuple          # (label, current value, new value) for values that already existed
    added: tuple             # (label, new value) for values that were empty or absent
    skipped: tuple = ()      # plain labels of the team owner's personal settings left out

    @property
    def changes(self):
        return bool(self.replaced or self.added)


def _empty(value):
    return value is None or value == '' or value == [] or value == {}


def _strings(value, depth=0):
    """Every string in the value; a ValueError when lists and objects nest deeper than MAX_NESTING."""
    if isinstance(value, (dict, list)) and depth >= MAX_NESTING:
        raise ValueError('nested too deep')
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth + 1)


def _allowed(section):
    return set(PROFILE_KEYS[section]) | set(PERSONAL.get(section, ()))


def read_profile(path):
    """A bounded regular JSON file holding only organization profile keys; never a credential."""
    path = Path(path)
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400
                or info.st_size > MAX_PROFILE_BYTES):
            raise _refusal('Choose the organization profile file itself (a JSON file under 64 KB).')
        with path.open('rb') as stream:
            raw = stream.read(MAX_PROFILE_BYTES + 1)
    except OSError:
        raise _refusal('That file could not be opened. Choose the organization profile file again.') from None
    if len(raw) > MAX_PROFILE_BYTES:
        raise _refusal('Choose the organization profile file itself (a JSON file under 64 KB).')
    try:
        profile = json.loads(raw.decode('utf-8-sig'))
        texts = list(_strings(profile))   # Walks the whole file, so nesting is checked before any secret short-circuit.
        holds_secret = any(contains_sensitive_material(text) for text in texts)
    except (UnicodeDecodeError, ValueError, RecursionError):   # RecursionError: nested deeper than Python reads.
        raise _refusal(NOT_A_PROFILE) from None
    if not isinstance(profile, dict) or not profile:
        raise _refusal(NOT_A_PROFILE)
    if set(profile) - set(PROFILE_KEYS):
        raise _refusal('The file has settings that are not part of an organization profile. '
                       'Ask the team owner for the profile file.')
    for section, values in profile.items():
        if not isinstance(values, dict):
            raise _refusal(f'The {GROUPS[section]} part of the profile must be a set of named values.')
        if set(values) - _allowed(section):
            raise _refusal('The file has settings that are not part of an organization profile. '
                           'Ask the team owner for the profile file.')
    if holds_secret:
        raise _refusal('The file looks like it holds a password or token. ' + CREDENTIAL_NOTE)
    if not any(key in PROFILE_KEYS[section] for section, values in profile.items() for key in values):
        if any(profile.values()):
            raise _refusal("The file holds only the team owner's personal settings, which are never imported. "
                           'Ask the team owner for the profile file.')
        raise _refusal('The profile file is empty. Ask the team owner for the complete profile file.')
    return profile


def _field_label(error):
    """The plain label for the field a validator names (such as atlassian.base_url); never the key itself."""
    parts = str(error).split(' ', 1)[0].split('.')
    section = parts[0]
    if len(parts) > 1 and parts[1] in LABELS.get(section, {}):
        return LABELS[section][parts[1]]
    return GROUPS.get(section)


def _validate(candidate, profile):
    """The validators the worker's load_config runs on this configuration (teams_reply.load_config)."""
    try:
        behavior = reply_behavior(candidate)
    except (ValueError, TypeError):
        if 'reply_behavior' in profile:
            raise _refusal('The watched repositories in the profile cannot be used. '
                           'Ask the team owner for a corrected profile file.') from None
        raise _refusal('Your saved reply settings are not readable. Correct them before importing.') from None
    try:
        org_profile.OrganizationProfile.from_config(candidate)
    except (org_profile.OrganizationProfileError, ValueError, TypeError) as error:
        label = _field_label(error)
        named = f'The value for {label} cannot be used.' if label else 'The profile has a value that cannot be used.'
        raise _refusal(named + ' Ask the team owner for a corrected profile file.') from None
    if 'connections' in candidate:
        from .connections import ConnectionDoctorError, ConnectionSettings
        try:
            ConnectionSettings.from_config(candidate)
        except (ConnectionDoctorError, ValueError, TypeError):
            raise _refusal('The sign-in connections in the profile cannot be used. '
                           'Ask the team owner for a corrected profile file.') from None
    if 'reply_behavior' in profile:
        candidate['reply_behavior'] = behavior
        candidate['reply_behavior_revision'] = behavior_revision(candidate)


def plan_import(current, profile, expected_bytes=None):
    """Merge the profile into the current configuration and validate it; nothing is written here."""
    if not isinstance(current, dict):
        raise _refusal('Your saved settings are not readable. Correct them before importing.')
    candidate = json.loads(json.dumps(current))
    replaced, added, groups, skipped = [], [], [], []
    for section, values in profile.items():
        existing = candidate.get(section)
        if existing is not None and not isinstance(existing, dict):
            raise _refusal(f'Your saved {GROUPS[section]} settings are not readable. Correct them before importing.')
        target = candidate.setdefault(section, {})
        for key, value in values.items():
            if key in PERSONAL.get(section, ()):
                skipped.append(PERSONAL[section][key])
                continue
            label = LABELS[section][key]
            if target.get(key) == value:
                continue
            (added.append((label, value)) if _empty(target.get(key))
             else replaced.append((label, target.get(key), value)))
            target[key] = value
            if GROUPS[section] not in groups:
                groups.append(GROUPS[section])
        if not target and existing is None:
            del candidate[section]
    _validate(candidate, profile)
    return ImportPlan(candidate, expected_bytes, tuple(groups), tuple(replaced), tuple(added), tuple(skipped))


def prepare_import(config_path, profile_path):
    """Read the profile and the current saved settings, then plan the import."""
    profile = read_profile(profile_path)
    config_path = Path(config_path)
    if config_path.exists():
        expected, current = read_config_snapshot(config_path)
    else:
        expected, current = None, {}
    return plan_import(current, profile, expected)


_NAME_KEYS = ('name', 'label', 'scope')
# Plain names for the fixed keys inside profile values; other names (servers, account kinds) are the owner's own.
PART_LABELS = {
    'console': 'Console', 'auth': 'Sign-in', 'staging_prefix': 'Staging name prefix',
    'staging_host_template': 'Staging host pattern', 'release_candidate_aliases': 'Release candidate names',
    'operational_procedures': 'Procedures', 'resource_path': 'Address path', 'scopes': 'Permissions',
    'description': 'Description', 'connection': 'Connection', 'off_by_default': 'Off by default', 'tag': 'Tag',
    'testing_instructions': 'Testing instructions', 'affected_pages': 'Affected pages',
    'rc_ready_prs': 'Release-ready pull requests', 'team': 'Team', 'story_points': 'Story points',
    'test_environment': 'Test environment', 'monitoring_source': 'Monitoring source', 'sprint': 'Sprint',
}


def _named(item):
    """A list entry by its name, then its other values in parentheses."""
    name = next((key for key in _NAME_KEYS if isinstance(item.get(key), str)), None)
    if name is None:
        return _shown(item)
    rest = [PART_LABELS.get(key, key) if value is True else _shown(value)
            for key, value in item.items() if key != name and key not in HIDDEN_PARTS and value is not False]
    return item[name] + (f' ({", ".join(rest)})' if rest else '')


def _entry(name, value):
    name = PART_LABELS.get(name, name)
    if _empty(value):
        return str(name)
    if isinstance(value, dict):
        return f'{name} ({_shown(value)})'
    return f'{name}: {_shown(value)}'


def _shown(value):
    """The whole value in plain words: lists joined with commas, objects by their names, never raw JSON."""
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if isinstance(value, list):
        return ', '.join(_named(item) if isinstance(item, dict) else _shown(item) for item in value)
    if isinstance(value, dict):
        return '; '.join(_entry(name, item) for name, item in value.items())
    return str(value)


def describe(plan):
    """Plain review text: what the profile sets, every value it replaces, every value it adds, what it skips.

    A profile has at most 20 keys, so every change is listed; nothing is hidden behind a count. The fixed note
    that nothing else changes stays above the dialog's buttons (desktop_org_import.SAFE_NOTE).
    """
    if not plan.changes:
        return 'This profile matches your current settings. Nothing needs to change.'
    lines = ['This profile sets: ' + ', '.join(plan.groups) + '.']
    if plan.replaced:
        lines += ['', 'It replaces values you already have:',
                  *(f'• {label}' if label in LABEL_ONLY else f'• {label}: {_shown(old)} → {_shown(new)}'
                    for label, old, new in plan.replaced)]
    if plan.added:
        lines += ['', 'It adds:', *(f'• {label}' if label in LABEL_ONLY else f'• {label}: {_shown(new)}'
                                    for label, new in plan.added)]
    if plan.skipped:
        lines += ['', "Not imported (the team owner's personal settings):", *(f'• {label}' for label in plan.skipped)]
    return '\n'.join(lines)


def apply_import(config_path, plan):
    """Write the reviewed plan only if the saved settings are still the ones that were read."""
    config_path = Path(config_path)
    parent = config_path.parent
    if plan.expected_bytes is None:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or getattr(parent, 'is_junction', lambda: False)():
        raise _refusal('Your settings folder is a shortcut to another folder, so the profile cannot be saved.')
    with config_edit_lock(config_path):
        if plan.expected_bytes is None and config_path.exists():
            raise _refusal('Settings changed while you were reviewing. Import the profile again.')
        try:
            atomic_write_config(config_path, plan.candidate, expected_bytes=plan.expected_bytes)
        except ValueError as error:
            if 'changed elsewhere' in str(error):
                raise _refusal('Settings changed while you were reviewing. Import the profile again.') from None
            raise
    return plan.candidate
