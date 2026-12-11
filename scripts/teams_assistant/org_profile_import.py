"""Import an organization profile file that the team owner shares with coworkers.

A profile file holds only the organization values listed in the README's organization profile table: keys of
the atlassian, jenkins, connections and organization sections and reply_behavior.native_watched_repositories.
It never carries credentials; it may name the local files that hold them. Import refuses any other key and any
value that looks like a password or token, validates the merged configuration with the same organization
profile rules the worker uses, lists every value it adds or replaces, and writes only the listed values, only
if the private configuration is still the one that was read.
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
PROFILE_KEYS = {
    'atlassian': ('base_url', 'projects', 'spaces', 'env_file', 'bitbucket_workspace', 'owner_account_ids',
                  'default_team_id', 'new_ticket_mentions', 'fields', 'workflow_rule_memories'),
    'jenkins': ('url',),
    'connections': ('oauth_servers', 'bot_aliases'),
    'organization': ('product_name', 'owner', 'hosts', 'environments', 'accounts', 'memory', 'work_collection',
                     'consent'),
    'reply_behavior': ('native_watched_repositories',),
}
GROUPS = {'atlassian': 'Jira, Confluence and Bitbucket', 'jenkins': 'Jenkins', 'connections': 'Sign-in connections',
          'organization': 'Organization details', 'reply_behavior': 'Watched repositories'}
CREDENTIAL_NOTE = 'Credentials are never imported. The profile only names the files that hold them.'


class ProfileImportError(ValueError):
    """The profile cannot be imported; the message says why and never repeats a value."""


@dataclass(frozen=True)
class ImportPlan:
    candidate: dict          # the full configuration to write
    expected_bytes: bytes | None
    groups: tuple            # plain group names the profile sets
    replaced: tuple          # (label, current value, new value) for values that already existed
    added: tuple             # (label, new value) for values that were empty or absent

    @property
    def changes(self):
        return bool(self.replaced or self.added)


def _empty(value):
    return value is None or value == '' or value == [] or value == {}


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def read_profile(path):
    """A bounded regular JSON file holding only organization profile keys; never a credential."""
    path = Path(path)
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400
                or info.st_size > MAX_PROFILE_BYTES):
            raise ProfileImportError('Choose the organization profile file itself (a JSON file under 64 KB).')
        with path.open('rb') as stream:
            raw = stream.read(MAX_PROFILE_BYTES + 1)
    except OSError:
        raise ProfileImportError('That file could not be opened. Choose the organization profile file again.') from None
    if len(raw) > MAX_PROFILE_BYTES:
        raise ProfileImportError('Choose the organization profile file itself (a JSON file under 64 KB).')
    try:
        profile = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        raise ProfileImportError('That file is not an organization profile. Ask the team owner for the profile file.') from None
    if not isinstance(profile, dict) or not profile:
        raise ProfileImportError('That file is not an organization profile. Ask the team owner for the profile file.')
    unknown = sorted(set(profile) - set(PROFILE_KEYS))
    for section, values in profile.items():
        if section not in PROFILE_KEYS:
            continue
        if not isinstance(values, dict):
            raise ProfileImportError(f'The {section} part of the profile must be a set of named values.')
        unknown += sorted(f'{section}.{key}' for key in set(values) - set(PROFILE_KEYS[section]))
    if unknown:
        raise ProfileImportError('The file has settings that are not part of an organization profile: '
                                 + ', '.join(unknown[:8]) + '. Ask the team owner for the profile file.')
    if not any(profile.values()):
        raise ProfileImportError('The profile file is empty. Ask the team owner for the complete profile file.')
    if any(contains_sensitive_material(text) for text in _strings(profile)):
        raise ProfileImportError('The file looks like it holds a password or token, so nothing was imported. '
                                 + CREDENTIAL_NOTE)
    return profile


def plan_import(current, profile, expected_bytes=None):
    """Merge the profile into the current configuration and validate it; nothing is written here."""
    if not isinstance(current, dict):
        raise ProfileImportError('The private configuration is not readable. Correct it before importing.')
    candidate = json.loads(json.dumps(current))
    replaced, added, groups = [], [], []
    for section, values in profile.items():
        existing = candidate.get(section)
        if existing is not None and not isinstance(existing, dict):
            raise ProfileImportError(f'Your saved {section} settings are not readable. Correct them before importing.')
        target = candidate.setdefault(section, {})
        for key, value in values.items():
            label = f'{GROUPS[section]}: {key.replace("_", " ")}'
            if target.get(key) == value:
                continue
            (added.append((label, value)) if _empty(target.get(key))
             else replaced.append((label, target.get(key), value)))
            target[key] = value
            if GROUPS[section] not in groups:
                groups.append(GROUPS[section])
    try:
        org_profile.OrganizationProfile.from_config(candidate)
        if 'reply_behavior' in profile:
            candidate['reply_behavior'] = reply_behavior(candidate)
            candidate['reply_behavior_revision'] = behavior_revision(candidate)
    except (org_profile.OrganizationProfileError, ValueError, TypeError) as error:
        raise ProfileImportError(f'The profile has a value that cannot be used: {error} '
                                 'Ask the team owner for a corrected profile file.') from None
    return ImportPlan(candidate, expected_bytes, tuple(groups), tuple(replaced), tuple(added))


def prepare_import(config_path, profile_path):
    """Read the profile and the current private configuration, then plan the import."""
    profile = read_profile(profile_path)
    config_path = Path(config_path)
    if config_path.exists():
        expected, current = read_config_snapshot(config_path)
    else:
        expected, current = None, {}
    return plan_import(current, profile, expected)


def _shown(value):
    """The whole value: the review never shortens what it is about to change."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def describe(plan):
    """Plain review text: what the profile sets, every value it replaces, then every value it adds.

    A profile has at most 22 keys, so every change is listed; nothing is hidden behind a count.
    """
    if not plan.changes:
        return 'This profile matches your current settings. Nothing needs to change.'
    lines = ['This profile sets: ' + ', '.join(plan.groups) + '.']
    if plan.replaced:
        lines += ['', 'It replaces values you already have:',
                  *(f'• {label}: {_shown(old)} → {_shown(new)}' for label, old, new in plan.replaced)]
    if plan.added:
        lines += ['', 'It adds:', *(f'• {label}: {_shown(new)}' for label, new in plan.added)]
    lines += ['', 'Nothing else changes. ' + CREDENTIAL_NOTE]
    return '\n'.join(lines)


def apply_import(config_path, plan):
    """Write the reviewed plan only if the private configuration is still the one that was read."""
    config_path = Path(config_path)
    parent = config_path.parent
    if plan.expected_bytes is None:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or getattr(parent, 'is_junction', lambda: False)():
        raise ProfileImportError('Settings cannot use a linked settings folder.')
    with config_edit_lock(config_path):
        if plan.expected_bytes is None and config_path.exists():
            raise ProfileImportError('Settings changed while you were reviewing. Import the profile again.')
        try:
            atomic_write_config(config_path, plan.candidate, expected_bytes=plan.expected_bytes)
        except ValueError as error:
            if 'changed elsewhere' in str(error):
                raise ProfileImportError('Settings changed while you were reviewing. Import the profile again.') from None
            raise
    return plan.candidate
