"""Organization profile: every organization-specific value the assistant uses, read from local config only.

The repository ships no organization data. Hosts, the Bitbucket workspace, the Jenkins controller, people,
account ids, environment names and saved-memory names come from the private worker configuration (the
``organization`` section plus the existing ``atlassian``, ``jenkins``, ``connections`` and ``reply_behavior``
sections). ``teams_reply.main`` installs the validated profile for the process; every module reads
``active()``. An absent value disables the capability that needs it: allowlists built from it never match
and no organization default exists. See SPEC-org-profile in the delivery evidence and the README.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import threading
from types import MappingProxyType
import urllib.parse


class OrganizationProfileError(ValueError):
    """A profile value is malformed; the message names the field and never echoes the value."""


NEVER = '(?!)'   # A pattern that matches nothing: the allowlist for an absent value.
JIRA_FIELD_NAMES = ('testing_instructions', 'affected_pages', 'rc_ready_prs', 'team', 'story_points',
                    'test_environment', 'monitoring_source', 'sprint')
STAGING_NUMBER = '[1-9][0-9]{0,59}'
SCOPE_ENVIRONMENT = 'UTOPIA_WORK_BROWSER_SCOPE'

_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
_WORKSPACE = re.compile(r'[a-z0-9][a-z0-9_.-]{0,62}\Z')
_ACCOUNT_ID = re.compile(r'[0-9A-Za-z:_-]{6,128}\Z')
_TEAM_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z')
_CUSTOM_FIELD = re.compile(r'customfield_[0-9]{1,8}\Z')
_MEMORY_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,79}\Z')
_SERVER_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
_ACCOUNT_KIND = re.compile(r'[a-z][a-z0-9_]{0,15}\Z')
_PERSON_NAME = re.compile(r"[^\W\d_](?:[^\W\d_]|[ .'-]){1,79}\Z")
_ALIAS = re.compile(r"[^\W\d_][^\W\d_'-]{0,39}\Z")
_STAGING_PREFIX = re.compile(r'[a-z]{2,16}\Z')
_RELEASE_ALIAS = re.compile(r'[a-z0-9][a-z0-9_.-]{0,62}\Z')
_FILE_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
_JENKINS_PATH = re.compile(r'(?:/[A-Za-z0-9_.-]+)*/?\Z')
_PRINTABLE = re.compile(r'[^\x00-\x1f\x7f]{1,160}\Z')
_ORGANIZATION_KEYS = {'product_name', 'owner', 'hosts', 'environments', 'accounts', 'memory', 'work_collection', 'consent'}
_CREDENTIAL_KEY = re.compile(r'[A-Z][A-Z0-9_]{1,63}\Z')
_CREDENTIAL_PREFIX = re.compile(r'[A-Z][A-Z0-9_]{0,30}_\Z')
_RESOURCE_PATH = re.compile(r'(?:/[A-Za-z0-9._-]{1,64}){1,8}\Z')
_SCOPE = re.compile(r'[A-Za-z0-9:._-]{1,64}\Z')
# Neutral key names in the owner's credential files; an organization overrides them in organization.owner.credential_keys.
DEFAULT_CREDENTIAL_KEYS = {'email': 'ATLASSIAN_EMAIL', 'jira_token': 'ATLASSIAN_TOKEN', 'bitbucket_token': 'BITBUCKET_ACCESS_TOKEN'}
DEFAULT_ATLASSIAN_PREFIXES = ('ATLASSIAN_',)


def _fail(name, rule):
    raise OrganizationProfileError(f'{name} {rule}.')


def _mapping(value, name, allowed):
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) - set(allowed):
        _fail(name, 'must be an object with only the keys ' + ', '.join(sorted(allowed)))
    return value


def _list(value, name, limit, check, rule):
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > limit or any(not isinstance(item, str) or not check(item) for item in value):
        _fail(name, f'must be a list of at most {limit} {rule}')
    if len(set(value)) != len(value):
        _fail(name, 'must not repeat a value')
    return tuple(value)


def host_name(value):
    """True for a lowercase DNS host name with at least two labels; never an IP, wildcard or port."""
    if not isinstance(value, str) or not 3 <= len(value) <= 253 or value != value.lower():
        return False
    labels = value.split('.')
    return len(labels) >= 2 and all(_HOST_LABEL.fullmatch(label) for label in labels) and not labels[-1].isdigit()


def _host(value, name):
    if value is None or value == '':
        return ''
    if not host_name(value):
        _fail(name, 'must be a lowercase DNS host name with at least two labels')
    return value


def _staging_template(value, name):
    if value is None or value == '':
        return ''
    if not isinstance(value, str) or value.count('{n}') != 1:
        _fail(name, 'must contain {n} exactly once')
    first, _, rest = value.partition('.')
    if '{n}' not in first or not rest:
        _fail(name, 'must put {n} in the first host label')
    if not host_name(value.replace('{n}', '1')):
        _fail(name, 'must be a lowercase DNS host name once {n} is a number')
    return value


def _origin(value, name):
    if value is None or value == '':
        return ''
    parsed = urllib.parse.urlsplit(value) if isinstance(value, str) else None
    if (parsed is None or parsed.scheme != 'https' or not host_name(parsed.hostname or '') or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.port not in (None, 443)
            or not _JENKINS_PATH.fullmatch(parsed.path or '/') or any(part in ('.', '..') for part in parsed.path.split('/'))
            or any(ord(character) < 33 or ord(character) > 126 for character in value)):
        _fail(name, 'must be an https:// address on a DNS host name')
    return 'https://' + parsed.hostname + parsed.path.rstrip('/')


def _atlassian_site(value):
    if value is None or value == '':
        return ''
    parsed = urllib.parse.urlsplit(value) if isinstance(value, str) else None
    if (parsed is None or parsed.scheme != 'https' or not (parsed.hostname or '').endswith('.atlassian.net')
            or not host_name(parsed.hostname) or parsed.username or parsed.password or parsed.port
            or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
        _fail('atlassian.base_url', 'must be the https:// root address of an Atlassian site')
    return 'https://' + parsed.hostname


def _folder(value, name):
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > 400 or '\x00' in value or not Path(value).expanduser().is_absolute():
        _fail(name, 'must be an absolute or ~/ folder path')
    return Path(value).expanduser()


def _path(value, name):
    if not isinstance(value, str) or not value or len(value) > 400 or '\x00' in value:
        _fail(name, 'must be a non-empty path')
    path = Path(value).expanduser()
    if not path.is_absolute() or not _FILE_NAME.fullmatch(path.name):
        _fail(name, 'must be an absolute or ~/ path ending in a plain file name')
    return path


@dataclass(frozen=True)
class ConsentScope:
    """One OAuth scope switch on the product consent page: its exact label, optional badge and default state."""
    scope: str
    label: str
    tag: str = ''
    off_by_default: bool = False


def _credential_keys(value):
    keys = _mapping(value, 'organization.owner.credential_keys', {*DEFAULT_CREDENTIAL_KEYS, 'atlassian_prefixes'})
    names = {name: keys.get(name, default) for name, default in DEFAULT_CREDENTIAL_KEYS.items()}
    if any(not isinstance(item, str) or not _CREDENTIAL_KEY.fullmatch(item) for item in names.values()):
        _fail('organization.owner.credential_keys', 'names must be upper-case KEY names')
    prefixes = _list(keys.get('atlassian_prefixes'), 'organization.owner.credential_keys.atlassian_prefixes', 4,
                     _CREDENTIAL_PREFIX.fullmatch, 'upper-case prefixes ending in _') or DEFAULT_ATLASSIAN_PREFIXES
    return MappingProxyType(names), prefixes


def _consent(value):
    consent = _mapping(value, 'organization.consent', {'resource_path', 'scopes'})
    path = consent.get('resource_path') or ''
    if path and not (isinstance(path, str) and _RESOURCE_PATH.fullmatch(path)):
        _fail('organization.consent.resource_path', 'must be an absolute URL path such as /mcp')
    scopes = consent.get('scopes') or []
    if not isinstance(scopes, list) or len(scopes) > 20:
        _fail('organization.consent.scopes', 'must be a list of at most 20 scopes')
    result = []
    for item in scopes:
        if (not isinstance(item, dict) or not {'scope', 'label'} <= set(item) or set(item) - {'scope', 'label', 'tag', 'off_by_default'}
                or not isinstance(item['scope'], str) or not _SCOPE.fullmatch(item['scope'])
                or not isinstance(item['label'], str) or not _PRINTABLE.fullmatch(item['label']) or len(item['label']) > 80
                or not isinstance(item.get('tag', ''), str) or len(item.get('tag', '')) > 40
                or (item.get('tag') and not _PRINTABLE.fullmatch(item['tag']))
                or type(item.get('off_by_default', False)) is not bool):
            _fail('organization.consent.scopes', 'entries need a scope id, a label and optional tag/off_by_default')
        result.append(ConsentScope(item['scope'], item['label'], item.get('tag', ''), item.get('off_by_default', False)))
    if len({item.scope for item in result}) != len(result):
        _fail('organization.consent.scopes', 'must not repeat a scope')
    return path, tuple(result)


@dataclass(frozen=True)
class AccountKind:
    kind: str
    description: str
    connection: str


@dataclass(frozen=True)
class OrganizationProfile:
    """Validated organization values; the default instance is EMPTY (every capability unavailable)."""
    product_name: str = ''
    atlassian_site: str = ''
    bitbucket_workspace: str = ''
    jira_fields: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    owner_team_id: str = ''
    owner_account_ids: frozenset = frozenset()
    new_ticket_mentions: tuple = ()          # ((account_id, display_name), ...)
    workflow_rule_memories: tuple = ()
    jenkins_origin: str = ''
    bot_aliases: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    accounts: tuple = ()                     # (AccountKind, ...)
    owner_display_names: tuple = ()
    owner_aliases: tuple = ()
    credential_files: tuple = ()             # absolute Paths
    delivery_credentials: Path | None = None
    console_hosts: frozenset = frozenset()
    auth_host: str = ''
    staging_prefix: str = ''
    staging_host_template: str = ''
    release_candidate_aliases: tuple = ()
    operational_procedures: tuple = ()
    work_collection: Path | None = None      # the folder that holds the owner's work repositories
    credential_keys: MappingProxyType = field(default_factory=lambda: MappingProxyType(dict(DEFAULT_CREDENTIAL_KEYS)))
    atlassian_credential_prefixes: tuple = DEFAULT_ATLASSIAN_PREFIXES
    consent_resource_path: str = ''          # OAuth protected-resource path on the consent host
    consent_scopes: tuple = ()               # (ConsentScope, ...)

    # ---------------------------------------------------------------- loading

    @classmethod
    def from_config(cls, config):
        """Assemble and validate the profile from one worker configuration; malformed values fail closed."""
        if not isinstance(config, dict):
            raise OrganizationProfileError('The configuration must be an object.')
        organization = _mapping(config.get('organization'), 'organization', _ORGANIZATION_KEYS)
        atlassian = config.get('atlassian') if isinstance(config.get('atlassian'), dict) else {}
        jenkins = config.get('jenkins') if isinstance(config.get('jenkins'), dict) else {}
        connections = config.get('connections') if isinstance(config.get('connections'), dict) else {}
        owner = _mapping(organization.get('owner'), 'organization.owner',
                         {'display_names', 'aliases', 'credential_files', 'delivery_credentials', 'credential_keys'})
        credential_keys, credential_prefixes = _credential_keys(owner.get('credential_keys'))
        consent_path, consent_scopes = _consent(organization.get('consent'))
        hosts = _mapping(organization.get('hosts'), 'organization.hosts', {'console', 'auth'})
        environments = _mapping(organization.get('environments'), 'organization.environments',
                                {'staging_prefix', 'staging_host_template', 'release_candidate_aliases'})
        memory = _mapping(organization.get('memory'), 'organization.memory', {'operational_procedures'})

        product = organization.get('product_name', '')
        if product and not (isinstance(product, str) and len(product) <= 40 and _PRINTABLE.fullmatch(product)):
            _fail('organization.product_name', 'must be 1 to 40 printable characters')
        workspace = atlassian.get('bitbucket_workspace') or ''
        if workspace and not (isinstance(workspace, str) and _WORKSPACE.fullmatch(workspace)):
            _fail('atlassian.bitbucket_workspace', 'must be a lowercase Bitbucket workspace slug')
        fields = _mapping(atlassian.get('fields'), 'atlassian.fields', JIRA_FIELD_NAMES)
        if any(not isinstance(value, str) or not _CUSTOM_FIELD.fullmatch(value) for value in fields.values()):
            _fail('atlassian.fields', 'values must be Jira field ids such as customfield_10010')
        team = atlassian.get('default_team_id') or ''
        if team and not (isinstance(team, str) and _TEAM_ID.fullmatch(team)):
            _fail('atlassian.default_team_id', 'must be an Atlassian team id (UUID)')
        account_ids = _list(atlassian.get('owner_account_ids'), 'atlassian.owner_account_ids', 8,
                            _ACCOUNT_ID.fullmatch, 'Atlassian account ids')
        mentions = atlassian.get('new_ticket_mentions')
        if mentions is not None and (not isinstance(mentions, list) or len(mentions) > 4 or any(
                not isinstance(item, dict) or set(item) != {'account_id', 'name'}
                or not isinstance(item['account_id'], str) or not _ACCOUNT_ID.fullmatch(item['account_id'])
                or not isinstance(item['name'], str) or not _PERSON_NAME.fullmatch(item['name']) for item in mentions)):
            _fail('atlassian.new_ticket_mentions', 'must be a list of at most 4 {account_id, name} people')
        rules = _list(atlassian.get('workflow_rule_memories'), 'atlassian.workflow_rule_memories', 8,
                      _MEMORY_NAME.fullmatch, 'saved memory names')

        servers = connections.get('oauth_servers') if isinstance(connections.get('oauth_servers'), dict) else {}
        aws_server = connections.get('aws_server', 'cloudwatch')
        aliases = _mapping(connections.get('bot_aliases'), 'connections.bot_aliases', servers)
        if any(not isinstance(value, str) or not _SERVER_NAME.fullmatch(value) or value in servers
               for value in aliases.values()) or len(set(aliases.values())) != len(aliases):
            _fail('connections.bot_aliases', 'must map configured OAuth servers to distinct new MCP server names')
        accounts_section = organization.get('accounts') or {}
        if not isinstance(accounts_section, dict) or len(accounts_section) > 4:
            _fail('organization.accounts', 'must map at most 4 account kinds to {description, connection}')
        accounts = []
        for kind, value in accounts_section.items():   # Configured order: it is the order the classifier reads.
            if (not _ACCOUNT_KIND.fullmatch(str(kind)) or not isinstance(value, dict) or set(value) != {'description', 'connection'}
                    or not isinstance(value['description'], str) or not _PRINTABLE.fullmatch(value['description'])
                    or value['connection'] not in (*servers, aws_server)):
                _fail('organization.accounts', 'entries need a lowercase kind, a short description and a configured connection')
            accounts.append(AccountKind(kind, value['description'], value['connection']))

        display_names = _list(owner.get('display_names'), 'organization.owner.display_names', 4,
                              _PERSON_NAME.fullmatch, 'person names')
        owner_aliases = _list(owner.get('aliases'), 'organization.owner.aliases', 4, _ALIAS.fullmatch, 'single-word names')
        credential_files = [_path(item, 'organization.owner.credential_files') for item in
                            _list(owner.get('credential_files'), 'organization.owner.credential_files', 8, bool, 'paths')]
        delivery = owner.get('delivery_credentials')
        delivery = _path(delivery, 'organization.owner.delivery_credentials') if delivery else None
        if delivery is not None and delivery not in credential_files:
            credential_files.append(delivery)

        console = _list(hosts.get('console'), 'organization.hosts.console', 8, host_name, 'DNS host names')
        prefix = environments.get('staging_prefix') or ''
        if prefix and not (isinstance(prefix, str) and _STAGING_PREFIX.fullmatch(prefix)):
            _fail('organization.environments.staging_prefix', 'must be 2 to 16 lowercase letters')
        if prefix in ('rc', 'prod', 'local'):
            _fail('organization.environments.staging_prefix', 'must not be a reserved environment name')
        release = _list(environments.get('release_candidate_aliases'), 'organization.environments.release_candidate_aliases',
                        4, _RELEASE_ALIAS.fullmatch, 'lowercase names')
        procedures = _list(memory.get('operational_procedures'), 'organization.memory.operational_procedures', 12,
                           _MEMORY_NAME.fullmatch, 'saved memory names')
        return cls(product_name=product or '', atlassian_site=_atlassian_site(atlassian.get('base_url')),
                   bitbucket_workspace=workspace, jira_fields=MappingProxyType(dict(fields)), owner_team_id=team,
                   owner_account_ids=frozenset(account_ids),
                   new_ticket_mentions=tuple((item['account_id'], item['name']) for item in mentions or ()),
                   workflow_rule_memories=rules, jenkins_origin=_origin(jenkins.get('url'), 'jenkins.url'),
                   bot_aliases=MappingProxyType(dict(aliases)), accounts=tuple(accounts),
                   owner_display_names=display_names, owner_aliases=owner_aliases,
                   credential_files=tuple(credential_files), delivery_credentials=delivery,
                   console_hosts=frozenset(console), auth_host=_host(hosts.get('auth'), 'organization.hosts.auth'),
                   staging_prefix=prefix,
                   staging_host_template=_staging_template(environments.get('staging_host_template'),
                                                           'organization.environments.staging_host_template'),
                   release_candidate_aliases=release, operational_procedures=procedures,
                   work_collection=_folder(organization.get('work_collection'), 'organization.work_collection'),
                   credential_keys=credential_keys, atlassian_credential_prefixes=credential_prefixes,
                   consent_resource_path=consent_path, consent_scopes=consent_scopes)

    # ---------------------------------------------------------------- derived values

    @property
    def product_label(self):
        return self.product_name or 'the product'

    @property
    def workspace_pattern(self):
        """The escaped Bitbucket workspace for URL/path regexes, or a pattern that matches nothing."""
        return re.escape(self.bitbucket_workspace) if self.bitbucket_workspace else NEVER

    @property
    def jenkins_browser_origin(self):
        """The Jenkins origin the owned browser may use: only a root controller (no path), else ''."""
        return self.jenkins_origin if self.jenkins_origin.count('/') == 2 else ''

    def staging_host_pattern(self):
        """Full-match pattern for numbered staging hosts: escaped literal parts around one bounded number."""
        if not self.staging_host_template:
            return re.compile(NEVER)
        before, _, after = self.staging_host_template.partition('{n}')
        return re.compile(re.escape(before) + STAGING_NUMBER + re.escape(after) + r'\Z')

    def is_work_host(self, host):
        """True only for an exact console host or a numbered staging host."""
        return isinstance(host, str) and (host in self.console_hosts or bool(self.staging_host_pattern().fullmatch(host)))

    def staging_environment(self, number='N'):
        return self.staging_prefix + str(number) if self.staging_prefix else ''

    def environment_names(self):
        """Human text naming the recognized environments, for prompts and refusals."""
        staging = [self.staging_environment(1) + '..' + self.staging_environment()] if self.staging_prefix else []
        return ', '.join(['local', *staging, 'RC']) + ' or prod'

    def owner_name_pattern(self):
        """Word-bounded escaped owner names (display names and aliases); never matches when none are configured."""
        names = [*self.owner_display_names, *self.owner_aliases]
        if not names:
            return re.compile(NEVER)
        return re.compile(r'\b(?:' + '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True)) + r')\b', re.I)

    def bot_server_name(self, server):
        """The bot's own registration name for an owner OAuth server; never the owner's own name."""
        return self.bot_aliases.get(server) or (server + '-bot')[:64]

    def account_kinds(self):
        return tuple(account.kind for account in self.accounts)

    def jira_field(self, name):
        """The configured Jira field id for a known friendly name, or ''."""
        return self.jira_fields.get(name, '')

    def readiness(self):
        """Which organization capabilities are configured (booleans only, never the values), for doctor output."""
        return {'atlassian_site': bool(self.atlassian_site), 'bitbucket_workspace': bool(self.bitbucket_workspace),
                'jenkins': bool(self.jenkins_origin), 'console_hosts': bool(self.console_hosts),
                'staging_environments': bool(self.staging_prefix and self.staging_host_template),
                'consent': bool(self.auth_host and self.consent_resource_path and self.consent_scopes),
                'owner_identity': bool(self.owner_display_names or self.owner_account_ids),
                'new_ticket_mentions': bool(self.new_ticket_mentions), 'team': bool(self.owner_team_id),
                'jira_custom_fields': sorted(self.jira_fields), 'account_kinds': list(self.account_kinds()),
                'delivery_credentials': self.delivery_credentials is not None,
                'work_collection': self.work_collection is not None}

    def browser_scope(self):
        """The exact scope handed to the work-browser driver; it re-validates every value."""
        return {'console_hosts': sorted(self.console_hosts), 'staging_host_template': self.staging_host_template,
                'auth_host': self.auth_host, 'jenkins_origin': self.jenkins_browser_origin}

    def browser_scope_environment(self):
        return {SCOPE_ENVIRONMENT: json.dumps(self.browser_scope(), separators=(',', ':'), sort_keys=True)}


def valid_account_selection(selection, profile=None):
    """True for a duplicate-free list of the profile's account kinds (an empty list is always valid)."""
    kinds = set((profile or active()).account_kinds())
    return (isinstance(selection, (list, tuple)) and len(selection) <= len(kinds)
            and all(type(item) is str for item in selection) and len(set(selection)) == len(selection)
            and not set(selection) - kinds)


EMPTY = OrganizationProfile()
_lock = threading.Lock()
_active = EMPTY
_listeners = []


def active():
    """The installed profile for this process, or EMPTY (every organization capability unavailable)."""
    return _active


def on_install(listener):
    """Register listener(profile), called after every install: state derived from the profile must never stay
    built from an earlier one (for example the secret registry's credential files)."""
    with _lock:
        if listener not in _listeners:
            _listeners.append(listener)


def install(profile):
    global _active
    if not isinstance(profile, OrganizationProfile):
        raise TypeError('install() needs an OrganizationProfile')
    with _lock:
        changed = profile != _active
        _active = profile
        listeners = tuple(_listeners)
    if changed:
        for listener in listeners:
            listener(profile)


def install_from_config(config):
    """Validate and install the profile of a configuration; a malformed profile raises and installs nothing."""
    profile = OrganizationProfile.from_config(config)
    install(profile)
    return profile


@contextmanager
def installed(profile):
    """Install a profile for the duration of a block, restoring the previous one afterwards."""
    previous = active()
    install(profile)
    try:
        yield profile
    finally:
        install(previous)
