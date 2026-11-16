"""Owner-account Jira issue writes: additive field updates, rule-checked transitions, proven-issue creation.

Owner rules (2026-11-03; policies.py holds the shared rules, org_profile.py the organization values):
- writes go through the owner's work Atlassian account (the connector's env file) in allowlisted projects only;
- updates never delete or clear: description and rich-text fields are appended, labels and components
  are added, and nothing is ever sent as null; summary, priority, team and story points may be set;
- an assignee is never the owner;
- transitions stop at Waiting for QA: closing or moving into QA is refused, and tickets already with QA
  are left alone; a transition that auto-assigns the owner is restored to the previous assignee;
- a new ticket needs proof (cited log, test, screenshot, browser or native evidence), no matching existing
  ticket, the requester attribution first in its description, the owner's team, and a comment tagging
  the configured people; it gets no sprint (sprints carry worked tickets only).
Site custom fields (team, story points, testing instructions, sprint, ...) are atlassian.fields in the
organization profile; a field that is not configured is not offered.
Every write records who asked (an attribution comment, or the description's first paragraph) and a
durable jira_update / jira_transition / jira_create receipt.
"""
import re

from . import org_profile, policies
from .atlassian_actions import AtlassianActionError, AtlassianActions, WriteFailed, _clean_content, to_adf
from .knowledge import ISSUE, KEY, Source
from .work_activity import _safe_text


MAX_EVIDENCE = 8
MAX_DUPLICATE_CANDIDATES = 8
# Friendly field name -> (Jira field id, value kind) for the fields every Jira site has.
CORE_FIELD_SPECS = {
    'summary': ('summary', 'text'),
    'description_append': ('description', 'adf_append'),
    'labels_add': ('labels', 'labels'),
    'components_add': ('components', 'components'),
    'priority': ('priority', 'priority'),
    'assignee': ('assignee', 'assignee'),
}
# Friendly field name -> (atlassian.fields profile name, value kind) for site custom fields.
CUSTOM_FIELD_SPECS = {
    'testing_instructions_append': ('testing_instructions', 'adf_append'),
    'affected_pages_append': ('affected_pages', 'adf_append'),
    'rc_ready_prs_append': ('rc_ready_prs', 'adf_append'),
    'team': ('team', 'team'),
    'story_points': ('story_points', 'points'),
    'test_environment': ('test_environment', 'options'),
    'monitoring_source': ('monitoring_source', 'option'),
}


def field_specs():
    """Friendly field name -> (Jira field id, value kind): the core fields plus the site custom fields configured in the profile."""
    profile = org_profile.active()
    specs = dict(CORE_FIELD_SPECS)
    for name, (profile_name, kind) in CUSTOM_FIELD_SPECS.items():
        field = profile.jira_field(profile_name)
        if field:
            specs[name] = (field, kind)
    return specs


def configured_schema(name, schema):
    """The tool schema the model sees: Jira field properties narrowed to the fields this site configures."""
    if name not in ('update_jira_issue', 'create_jira_issue'):
        return schema
    offered = set(field_specs())
    result = {**schema, 'properties': dict(schema['properties'])}
    fields = result['properties']['fields']
    result['properties']['fields'] = {**fields, 'properties': {key: value for key, value in fields['properties'].items() if key in offered}}
    return result


def _sprint_field():
    field = org_profile.active().jira_field('sprint')
    if not field:
        raise AtlassianActionError('Sprint changes need the Jira sprint field (atlassian.fields.sprint) to be configured.')
    return field
CREATE_EXCLUDED = ('summary', 'description_append')
DEFERRABLE = ('labels', 'points', 'team', 'adf_append', 'assignee')
STORY_POINTS = (1, 2, 3, 5, 8)
TEAM_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z')
ACCOUNT_ID = re.compile(r'[0-9A-Za-z:_-]{6,128}\Z')
LABEL = re.compile(r'[^\s,]{1,255}\Z')
_STOP = frozenset('the and for with that this from into when not but are was were has have had does did its our your '
                  'page issue bug error fails failing failed broken ticket'.split())

_FIELD_PROPERTIES = {
    'summary': {'type': 'string', 'maxLength': 255},
    'description_append': {'type': 'string', 'maxLength': 8000},
    'labels_add': {'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': {'type': 'string', 'maxLength': 255}},
    'components_add': {'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': {'type': 'string', 'maxLength': 255}},
    'priority': {'type': 'string', 'maxLength': 60},
    'assignee': {'type': 'string', 'maxLength': 200},
    'testing_instructions_append': {'type': 'string', 'maxLength': 8000},
    'affected_pages_append': {'type': 'string', 'maxLength': 8000},
    'rc_ready_prs_append': {'type': 'string', 'maxLength': 8000},
    'team': {'type': 'string', 'maxLength': 64},
    'story_points': {'type': 'integer', 'enum': list(STORY_POINTS)},
    'test_environment': {'type': 'array', 'minItems': 1, 'maxItems': 5, 'items': {'type': 'string', 'maxLength': 100}},
    'monitoring_source': {'type': 'string', 'maxLength': 100},
}
_KEY_SCHEMA = {'type': 'string', 'maxLength': 40}
MAX_SPRINT_CHANGES_PER_MESSAGE = 3      # owner rule: never bulk-move tickets between sprints
SPRINT_ACTIONS = ('remove_from_sprint', 'move_to_sprint')
HISTORY_FIELDS = ('sprint', 'fix version', 'status')
SCHEMAS = {
    'move_jira_issue_sprint': {'type': 'object', 'additionalProperties': False, 'required': ['issue_key', 'action'], 'properties': {
        'issue_key': _KEY_SCHEMA, 'action': {'type': 'string', 'enum': list(SPRINT_ACTIONS)},
        'sprint_id': {'type': 'integer', 'minimum': 1}}},
    'read_jira_issue_history': {'type': 'object', 'additionalProperties': False, 'required': ['issue_key'], 'properties': {
        'issue_key': _KEY_SCHEMA}},
    'update_jira_issue': {'type': 'object', 'additionalProperties': False, 'required': ['issue_key', 'fields'], 'properties': {
        'issue_key': _KEY_SCHEMA,
        'fields': {'type': 'object', 'additionalProperties': False, 'minProperties': 1, 'properties': _FIELD_PROPERTIES}}},
    'transition_jira_issue': {'type': 'object', 'additionalProperties': False, 'required': ['issue_key', 'transition'], 'properties': {
        'issue_key': _KEY_SCHEMA, 'transition': {'type': 'string', 'maxLength': 120}}},
    'create_jira_issue': {'type': 'object', 'additionalProperties': False,
        'required': ['project', 'issue_type', 'summary', 'description', 'evidence_source_ids'], 'properties': {
        'project': {'type': 'string', 'maxLength': 20}, 'issue_type': {'type': 'string', 'maxLength': 60},
        'summary': {'type': 'string', 'maxLength': 255}, 'description': {'type': 'string', 'maxLength': 8000},
        'evidence_source_ids': {'type': 'array', 'minItems': 1, 'maxItems': MAX_EVIDENCE, 'items': {'type': 'string', 'maxLength': 128}},
        'environment': {'type': 'string', 'maxLength': 60},
        'distinct_from': {'type': 'array', 'maxItems': MAX_DUPLICATE_CANDIDATES, 'items': _KEY_SCHEMA},
        'fields': {'type': 'object', 'additionalProperties': False,
                   'properties': {name: value for name, value in _FIELD_PROPERTIES.items() if name not in CREATE_EXCLUDED}}}},
}
DESCRIPTIONS = {
    'move_jira_issue_sprint': ('Take one requester-named Jira issue out of its open sprint (remove_from_sprint: back to the backlog) or '
                               'move it into an open sprint (move_to_sprint with sprint_id), as the owner. One ticket per call, never '
                               'bulk; closed sprints are refused. Read read_jira_issue_history first. A comment records who requested it.'),
    'read_jira_issue_history': ("Read a Jira issue's sprints (name, state, dates), fix versions (released or not, release date) and "
                                'the changelog of sprint, fix version and status changes: who changed what and when. Read-only evidence '
                                'for questions such as why a ticket is in a sprint.'),
    'update_jira_issue': ('Update an allowed-project Jira issue as the owner. Additive only: description_append, testing_instructions_append, '
                          'affected_pages_append and rc_ready_prs_append append (existing text is kept), labels_add/components_add add; '
                          'summary, priority, team (team id), story_points (1,2,3,5,8), test_environment and monitoring_source set. '
                          'assignee only when the requester asked, never the owner. Nothing is cleared. A comment records who requested it.'),
    'transition_jira_issue': ('Move an allowed-project Jira issue by transition name or destination status, as the owner. Tickets stop at '
                              'Waiting for QA: closing, Done, In QA, Acceptance and later are refused, and tickets already with QA stay put. '
                              'Fields a transition requires must be set first with update_jira_issue. A comment records who requested it.'),
    'create_jira_issue': ('Create a Jira issue for a PROVEN problem only, after searching for an existing ticket. evidence_source_ids must '
                          'cite this request\'s log, Datadog, screenshot, browser, native or isolated-test evidence; code, docs and '
                          'tickets do not prove an issue. A similar existing ticket is refused (acknowledge and comment on it instead; '
                          'list a reviewed, genuinely different ticket in distinct_from). The description starts with who requested it, '
                          'lists the evidence, gets the owner\'s team, and the configured people are tagged in a "new ticket added" comment.'),
}


def _sprints(value):
    """Sprint field values as bounded dicts (id, name, state, dates)."""
    result = []
    for item in value if isinstance(value, list) else ():
        if isinstance(item, dict) and type(item.get('id')) is int:
            result.append({name: (item['id'] if name == 'id' else str(item.get(name) or '')[:40])
                           for name in ('id', 'name', 'state', 'startDate', 'endDate', 'completeDate')})
    return result


class SprintHistory:
    """Mixin: read sprint/fix-version history and change sprints for one issue."""

    def issue_history(self, issue_key):
        """A Jira source: current sprints, fix versions and who changed sprint/fix version/status when."""
        key = issue_key.strip().upper() if isinstance(issue_key, str) else ''
        if not ISSUE.fullmatch(key) or key.rsplit('-', 1)[0] not in self._projects():
            raise AtlassianActionError('Give a Jira issue key in an allowed project.')
        sprint_field = org_profile.active().jira_field('sprint')
        fields = self._issue(key, 'summary,status,fixVersions' + (',' + sprint_field if sprint_field else ''))['fields']
        changes, start = [], 0
        for _page in range(5):
            page = self._get(f'/rest/api/3/issue/{key}/changelog', {'startAt': start, 'maxResults': 100})
            values = page.get('values', []) if isinstance(page.get('values'), list) else []
            for entry in values:
                for item in entry.get('items', []) if isinstance(entry, dict) else ():
                    field = str(item.get('field', '')).casefold() if isinstance(item, dict) else ''
                    if field in HISTORY_FIELDS:
                        changes.append((str(entry.get('created', ''))[:19], str((entry.get('author') or {}).get('displayName', 'someone'))[:80],
                                        str(item.get('field')), str(item.get('fromString') or '-')[:200], str(item.get('toString') or '-')[:200]))
            start += len(values)
            if page.get('isLast', True) or not values:
                break
        versions = [f"{item.get('name')} ({'released ' + str(item.get('releaseDate', '')) if item.get('released') else 'unreleased'})"
                    for item in fields.get('fixVersions') or () if isinstance(item, dict)]
        sprints = [f"{item['name']} [{item['state']}, {item['startDate'][:10]} to {(item['completeDate'] or item['endDate'])[:10]}, id {item['id']}]"
                   for item in _sprints(fields.get(sprint_field) if sprint_field else None)]
        lines = [f'{key}: {str(fields.get("summary", ""))[:160]}', f'Status: {(fields.get("status") or {}).get("name", "unknown")}',
                 'Sprints: ' + ('; '.join(sprints) or 'none'), 'Fix versions: ' + (', '.join(versions) or 'none'),
                 f'Changes (sprint, fix version, status; oldest first, {len(changes)} found):']
        if len(changes) > 40:
            lines.append(f'[{len(changes) - 40} older changes omitted]')
        lines += [f'- {when} {who}: {field} "{old}" -> "{new}"' for when, who, field, old, new in changes[-40:]]
        return Source('jira-history-' + key, f'{key} sprint and release history', _safe_text('\n'.join(lines), 9000),
                      self._url(key), 'jira')

    def change_sprint(self, issue_key, action, sprint_id=None):
        attribution_line = self._attribution()
        key = self._issue_key(issue_key)
        if action not in SPRINT_ACTIONS:
            raise AtlassianActionError('action is remove_from_sprint or move_to_sprint.')
        done = sum(1 for source in getattr(self.session, 'receipts', ()) or () if source.id.startswith('action-jira-sprint-'))
        if done >= MAX_SPRINT_CHANGES_PER_MESSAGE:
            raise AtlassianActionError('Sprint changes are one named ticket at a time, never in bulk; this message reached its limit.')
        sprint_field = _sprint_field()
        issue = self._issue(key, 'summary,' + sprint_field)['fields']
        open_sprints = [item for item in _sprints(issue.get(sprint_field)) if item['state'] in ('active', 'future')]
        if action == 'remove_from_sprint':
            if not open_sprints:
                raise AtlassianActionError(f'{key} is not in an open sprint; nothing was changed.')
            path, note = '/rest/agile/1.0/backlog/issue', 'Removed from ' + ', '.join(item['name'] for item in open_sprints) + ' (back to the backlog).'
        else:
            if type(sprint_id) is not int or sprint_id < 1:
                raise AtlassianActionError('move_to_sprint needs the sprint_id of an open sprint.')
            sprint = self._get(f'/rest/agile/1.0/sprint/{sprint_id}')
            if sprint.get('id') != sprint_id or sprint.get('state') not in ('active', 'future'):
                raise AtlassianActionError('That sprint is unavailable or closed; tickets move only into open sprints.')
            path, note = f'/rest/agile/1.0/sprint/{sprint_id}/issue', f'Moved to {str(sprint.get("name", sprint_id))[:80]}.'
        def write():
            self._write('POST', path, {'issues': [key]})
            return self._comment(key, note, attribution_line)
        comment = self._perform('jira_sprint', key, write)
        try:
            after = {item['id'] for item in _sprints(self._issue(key, sprint_field)['fields'].get(sprint_field))
                     if item['state'] in ('active', 'future')}
            ok = not after if action == 'remove_from_sprint' else sprint_id in after
            verification = 'sprint_verified' if ok else 'ALARM: the sprint field does not show the change'
        except AtlassianActionError:
            verification = 'unverified: re-fetch failed'
        return self._receipt('jira_sprint', key, f'{key} {issue.get("summary", "")}'[:180], self._url(key), action, attribution_line,
                             verification, note + ' ' + comment)


class JiraIssueActions(SprintHistory, AtlassianActions):
    """Owner-scoped Jira issue writes for one incoming message."""

    def __init__(self, knowledge, *, allowed_keys=None, **options):
        super().__init__(knowledge, **options)
        # Issue keys writes may touch: a create binds only the issue it made; None means unrestricted.
        self.allowed_keys = None if allowed_keys is None else {str(key).upper() for key in allowed_keys}
        self._myself = None

    def _write(self, method, path, payload):
        """Every issue-scoped write is bound to an allowed key; a create binds only the key it made."""
        match = re.match(r'/rest/api/3/issue/([A-Z][A-Z0-9_]{0,20}-[1-9][0-9]{0,10})(?:/|$)', path)
        if self.allowed_keys is not None and match and match[1] not in self.allowed_keys:
            raise AtlassianActionError(f'{match[1]} is not the issue this action created; nothing else is written.')
        return super()._write(method, path, payload)

    # -- identity and lookups

    def jira_owner(self):
        """The authenticated Jira account (the owner's work account) plus configured owner account ids."""
        if self._myself is None:
            value = self._get('/rest/api/3/myself')
            account = value.get('accountId')
            if not isinstance(account, str) or not ACCOUNT_ID.fullmatch(account):
                raise AtlassianActionError('The owner Jira identity is unavailable.')
            configured = self.knowledge.atlassian.get('owner_account_ids', [])
            ids = ({account} | set(org_profile.active().owner_account_ids)
                   | {item for item in configured if isinstance(item, str) and ACCOUNT_ID.fullmatch(item)})
            self._myself = {'ids': ids, 'name': str(value.get('displayName') or '')[:120]}
        return self._myself

    def _projects(self):
        projects = {str(item).upper() for item in self.knowledge.atlassian.get('projects', [])
                    if isinstance(item, str) and KEY.fullmatch(str(item).upper())}
        if not projects:
            raise AtlassianActionError('Jira issue writes need a configured project allowlist.')
        return projects

    def _issue_key(self, value):
        key = value.strip().upper() if isinstance(value, str) else ''
        if not ISSUE.fullmatch(key):
            raise AtlassianActionError('Give a valid Jira issue key.')
        if key.rsplit('-', 1)[0] not in self._projects():
            raise AtlassianActionError('That Jira project is not in the configured project allowlist.')
        if self.allowed_keys is not None and key not in self.allowed_keys:
            raise AtlassianActionError(f'{key} is not the issue this action created; nothing else is written.')
        return key

    def _issue(self, key, fields):
        issue = self._get('/rest/api/3/issue/' + key, {'fields': fields})
        if str(issue.get('key', '')).upper() != key or not isinstance(issue.get('fields'), dict):
            raise AtlassianActionError('That Jira issue is unavailable.')
        return issue

    def _url(self, key):
        base, _ = self._connect()
        return base + '/browse/' + key

    def _is_owner_account(self, account, name=''):
        owner = self.jira_owner()
        return (account in owner['ids'] or bool(org_profile.active().owner_name_pattern().search(name or ''))
                or bool(owner['name']) and ' '.join(str(name).split()).casefold() == owner['name'].casefold())

    def _assignee(self, value):
        value = _clean_content(value, 200).strip()
        if ACCOUNT_ID.fullmatch(value) and ':' in value:
            # A raw id says nothing about who it is: look the account up and apply the owner name check.
            try:
                user = self._get('/rest/api/3/user', {'accountId': value})
            except AtlassianActionError:
                user = {}
            if user.get('accountId') != value or not isinstance(user.get('displayName'), str):
                raise AtlassianActionError('That assignee account could not be verified; nothing was changed.')
            account, name = value, user['displayName']
        else:
            found = self._get('/rest/api/3/user/picker', {'query': value, 'maxResults': 10}).get('users', [])
            exact = [item for item in found if isinstance(item, dict)
                     and ' '.join(str(item.get('displayName', '')).split()).casefold() == ' '.join(value.split()).casefold()]
            if len(exact) != 1 or not isinstance(exact[0].get('accountId'), str):
                raise AtlassianActionError('Name exactly one Jira user (full display name) as the assignee.')
            account, name = exact[0]['accountId'], str(exact[0].get('displayName', ''))
        if self._is_owner_account(account, name or value):
            raise AtlassianActionError('Tickets are never assigned to the owner; choose another assignee.')
        return {'accountId': account}

    # -- field values

    @staticmethod
    def _allowed(meta, field, names):
        allowed = {str(item.get('name', item.get('value', ''))).casefold(): item for item in meta.get('allowedValues', [])
                   if isinstance(item, dict)}
        result = []
        for name in names:
            item = allowed.get(' '.join(str(name).split()).casefold())
            if item is None or not isinstance(item.get('id'), str):
                choices = ', '.join(sorted(str(value.get('name', value.get('value', ''))) for value in allowed.values())[:12])
                raise AtlassianActionError(f'"{str(name)[:60]}" is not an allowed {field} value. Allowed: {choices}.')
            result.append({'id': item['id']})
        return result

    @staticmethod
    def _name_list(values, label):
        if not isinstance(values, list) or not values or any(not isinstance(item, str) or not item.strip() for item in values):
            raise AtlassianActionError(f'{label} must be a non-empty list of names.')
        return [_clean_content(item, 255).strip() for item in values]

    def _appended(self, existing, text, attribution_line):
        """Existing rich text plus the attributed addition; existing content is never dropped."""
        addition = to_adf(_clean_content(text), attribution_line)['content']
        if existing is None or existing == '' or isinstance(existing, dict) and not adf_text(existing):
            return {'type': 'doc', 'version': 1, 'content': addition}
        if not isinstance(existing, dict) or existing.get('type') != 'doc' or not isinstance(existing.get('content'), list):
            raise AtlassianActionError('That field is not rich text; it cannot be appended safely.')
        return {'type': 'doc', 'version': 1, 'content': existing['content'] + addition}

    def _plan(self, fields, meta, current, attribution_line, *, creating=False):
        """(fields payload, update payload, expectations) for validated friendly fields."""
        specs = field_specs()
        if not isinstance(fields, dict) or not fields or set(fields) - set(specs):
            raise AtlassianActionError('Give one or more supported fields configured for this Jira site: ' + ', '.join(specs) + '.')
        payload, update, expect = {}, {}, {}
        for name, value in fields.items():
            field, kind = specs[name]
            field_meta = meta.get(field)
            if not isinstance(field_meta, dict):
                raise AtlassianActionError(f'{name} is not editable on this issue.')
            if value is None or value == '' or value == []:
                raise AtlassianActionError(f'{name} needs a value; fields are never cleared.')
            if kind == 'text':
                payload[field] = expect[field] = _clean_content(value, 255).replace('\n', ' ').strip()
            elif kind == 'adf_append':
                payload[field] = self._appended(None if creating else current.get(field), value, attribution_line)
                expect[field] = payload[field]
            elif kind == 'labels':
                labels = self._name_list(value, name)
                if any(not LABEL.fullmatch(item) for item in labels):
                    raise AtlassianActionError('Labels cannot contain spaces or commas.')
                present = set(current.get('labels') or ())
                added = [item for item in dict.fromkeys(labels) if item not in present]
                if added:
                    if creating:
                        payload[field] = added
                    else:
                        update[field] = [{'add': item} for item in added]
                expect[field] = present | set(labels)
            elif kind in ('components', 'options'):
                chosen = self._allowed(field_meta, name, self._name_list(value, name))
                present = {item.get('id') for item in current.get(field) or () if isinstance(item, dict)}
                added = [item for item in chosen if item['id'] not in present]
                if added:
                    if creating:
                        payload[field] = added
                    else:
                        update[field] = [{'add': item} for item in added]
                expect[field] = present | {item['id'] for item in chosen}
            elif kind in ('priority', 'option'):
                if not isinstance(value, str):
                    raise AtlassianActionError(f'{name} must be one allowed value name.')
                payload[field] = self._allowed(field_meta, name, [value])[0]
                expect[field] = payload[field]
            elif kind == 'assignee':
                if not isinstance(value, str):
                    raise AtlassianActionError('assignee must be a full display name or account id.')
                payload[field] = self._assignee(value)
                expect[field] = payload[field]
            elif kind == 'team':
                if not isinstance(value, str) or not TEAM_ID.fullmatch(value.strip()):
                    raise AtlassianActionError('team must be the Atlassian team id.')
                payload[field] = value.strip()
                expect[field] = {'id': payload[field]}
            else:
                if type(value) is not int or value not in STORY_POINTS:
                    raise AtlassianActionError('story_points must be one of 1, 2, 3, 5 or 8.')
                payload[field] = expect[field] = value
        return payload, update, expect

    def _verify(self, issue, expect):
        """Compare every planned field, including preserved values, with its typed readback."""
        fields, alarms = issue.get('fields', {}), []
        for field, wanted in expect.items():
            value = fields.get(field)
            if isinstance(wanted, set):
                present = {item if isinstance(item, str) else item.get('id')
                           for item in value if isinstance(item, (str, dict))} if isinstance(value, list) else set()
                matches = wanted <= present
            elif isinstance(wanted, dict):
                if wanted.get('type') == 'doc':
                    matches = (isinstance(value, dict) and value.get('type') == 'doc'
                               and value.get('content') == wanted['content'])
                else:
                    identifiers = {key: wanted[key] for key in ('id', 'accountId', 'key') if key in wanted}
                    if isinstance(value, str) and len(identifiers) == 1:
                        value = {next(iter(identifiers)): value}
                    matches = (bool(identifiers) and isinstance(value, dict)
                               and all(value.get(key) == item for key, item in identifiers.items()))
            else:
                matches = type(value) is not bool and value == wanted
            if not matches:
                alarms.append(f'{field} did not retain the requested value')
        return 'fields_verified' if not alarms else 'ALARM: ' + '; '.join(alarms)

    def _comment(self, key, text, attribution_line):
        """Best-effort attribution comment; the outcome is reported, never raised after the main write."""
        try:
            value = self._write('POST', f'/rest/api/3/issue/{key}/comment', {'body': to_adf(text, attribution_line)})
            return 'comment ' + str(value.get('id', 'posted'))[:24]
        except AtlassianActionError:
            return 'attribution comment failed'

    # -- update

    def build_update(self, issue_key, fields):
        """Validated edit payload without writing: (key, issue, payload, expectations, attribution)."""
        attribution_line = self._attribution()
        key = self._issue_key(issue_key)
        specs = field_specs()
        names = [specs[name][0] for name in fields if name in specs] if isinstance(fields, dict) else []
        issue = self._issue(key, ','.join(['summary', 'status'] + names))
        meta = self._get(f'/rest/api/3/issue/{key}/editmeta').get('fields', {})
        payload, update, expect = self._plan(fields, meta if isinstance(meta, dict) else {}, issue['fields'], attribution_line)
        body = {name: value for name, value in (('fields', payload), ('update', update)) if value}
        return key, issue, body, expect, attribution_line

    def update_issue(self, issue_key, fields):
        key, issue, body, expect, attribution_line = self.build_update(issue_key, fields)
        if not body:
            raise AtlassianActionError('Every requested value is already on the issue; nothing was written.')
        changed = sorted(name for name in fields)
        def write():
            self._write('PUT', f'/rest/api/3/issue/{key}', body)
            return self._comment(key, 'Updated fields: ' + ', '.join(changed) + '.', attribution_line)
        comment = self._perform('jira_update', key, write)
        try:
            verification = self._verify(self._issue(key, ','.join(expect)), expect)
        except AtlassianActionError:
            verification = 'unverified: re-fetch failed'
        summary = str(issue['fields'].get('summary', ''))
        return self._receipt('jira_update', key, f'{key} {summary}'[:180], self._url(key), comment, attribution_line,
                             verification, 'fields ' + ', '.join(changed))

    # -- transition

    def transition_issue(self, issue_key, transition):
        attribution_line = self._attribution()
        key = self._issue_key(issue_key)
        if not isinstance(transition, str) or not transition.strip() or len(transition) > 120:
            raise AtlassianActionError('Name the transition or destination status.')
        issue = self._issue(key, 'summary,status,assignee')
        current = str(issue['fields'].get('status', {}).get('name', ''))
        available = self._get(f'/rest/api/3/issue/{key}/transitions', {'expand': 'transitions.fields'}).get('transitions', [])
        options = [item for item in available if isinstance(item, dict) and isinstance(item.get('to'), dict)
                   and policies.status_name(item['to'].get('name')) != policies.status_name(current)]
        wanted = policies.status_name(transition)
        chosen = ([item for item in options if policies.status_name(item.get('name')) == wanted]
                  or [item for item in options if policies.status_name(item['to'].get('name')) == wanted])
        if len(chosen) != 1:
            listing = '; '.join(f'{item.get("name")} -> {item["to"].get("name")}' for item in options[:12]) or 'none'
            raise AtlassianActionError(f'No single transition "{transition[:60]}" from {current}. Available: {listing}.')
        chosen = chosen[0]
        destination = str(chosen['to'].get('name', ''))
        refusal = policies.refused_transition(current, destination, chosen['to'].get('statusCategory', {}).get('key', ''))
        if refusal:
            raise AtlassianActionError(refusal)
        required = [str(meta.get('name', field)) for field, meta in (chosen.get('fields') or {}).items()
                    if isinstance(meta, dict) and meta.get('required') and not meta.get('hasDefaultValue')]
        if required:
            raise AtlassianActionError(f'{chosen.get("name")} requires {", ".join(required[:8])}; set them with update_jira_issue first.')
        before = (issue['fields'].get('assignee') or {}).get('accountId')
        rules = ', '.join(policies.workflow_rules())
        owner_ids = self.jira_owner()['ids']
        def write():
            try:
                self._write('POST', f'/rest/api/3/issue/{key}/transitions', {'transition': {'id': str(chosen.get('id'))}})
            except WriteFailed as error:
                # The owner's saved Jira workflow notes: a 400 is sometimes a lie; the move may have applied.
                if error.status != 400 or self._status(key) != policies.status_name(destination):
                    raise
            notes = [self._comment(key, f'Moved from {current} to {destination}.', attribution_line)]
            try:
                after = (self._issue(key, 'assignee')['fields'].get('assignee') or {}).get('accountId')
            except AtlassianActionError:
                return notes + ['ALARM: the assignee could not be re-checked']
            if after != before and after in owner_ids:
                try:
                    self._write('PUT', f'/rest/api/3/issue/{key}/assignee', {'accountId': before})
                    notes.append('owner auto-assignment restored')
                except AtlassianActionError:
                    notes.append('ALARM: owner auto-assignment could not be restored')
            return notes
        notes = self._perform('jira_transition', key, write)
        status = self._status(key)
        verification = ('status_verified' if status == policies.status_name(destination) else f'ALARM: status is {status}')
        if any(note.startswith('ALARM') for note in notes):
            verification = '; '.join([verification] + [note for note in notes if note.startswith('ALARM')])
        summary = str(issue['fields'].get('summary', ''))
        return self._receipt('jira_transition', key, f'{key} {summary}'[:180], self._url(key), destination, attribution_line,
                             verification, f'{current} -> {destination}; {"; ".join(notes)}; rules: {rules}')

    def _status(self, key):
        try:
            return policies.status_name(self._issue(key, 'status')['fields'].get('status', {}).get('name'))
        except AtlassianActionError:
            return 'unknown'

    # -- create

    def duplicates(self, project, summary, distinct_from=()):
        """Recent issues in the project whose summary shares most of this summary's distinctive word stems.

        Two bounded searches: every distinctive word, then (when that finds nothing) the three longest,
        so a reworded report ("shared fairly" vs "fair share") still meets the existing ticket."""
        words = [word for word in dict.fromkeys(re.findall(r'[a-z0-9]{3,}', summary.lower())) if word not in _STOP][:6]
        if not words:
            return []
        stems = lambda text: {word[:4] for word in re.findall(r'[a-z0-9]{3,}', text.lower()) if word not in _STOP}
        wanted, excluded, result = stems(' '.join(words)), {str(item).upper() for item in distinct_from or ()}, []
        for terms in (words, sorted(words, key=len, reverse=True)[:3]):
            jql = f'project = "{project}" AND text ~ "{" ".join(terms)}" ORDER BY created DESC'
            found = self._get('/rest/api/3/search/jql', {'jql': jql, 'fields': 'summary,status', 'maxResults': MAX_DUPLICATE_CANDIDATES})
            for item in found.get('issues', []) if isinstance(found.get('issues'), list) else ():
                key = str(item.get('key', '')).upper() if isinstance(item, dict) else ''
                title = str((item.get('fields') or {}).get('summary', '')) if ISSUE.fullmatch(key) else ''
                if (key and key not in excluded and all(key != known for known, _title in result)
                        and len(wanted & stems(title)) >= max(2, round(0.6 * len(wanted)))):
                    result.append((key, re.sub(r'\s+', ' ', title)[:120]))
            if result or len(words) <= 3:
                break
        return result

    def build_create(self, project, issue_type, summary, description, *, evidence, environment=None, fields=None, distinct_from=()):
        """Validated create payload without writing: (project, payload, attribution)."""
        attribution_line = self._attribution()
        project = project.strip().upper() if isinstance(project, str) else ''
        if not KEY.fullmatch(project) or project not in self._projects():
            raise AtlassianActionError('That Jira project is not in the configured project allowlist.')
        proof = [source for source in evidence or () if getattr(source, 'origin', None) in policies.EVIDENCE_ORIGINS
                 or policies.EVIDENCE_RECEIPT.fullmatch(getattr(source, 'id', '') or '')]
        if not proof or len(proof) != len(evidence or ()):
            raise AtlassianActionError('A ticket is created only for a proven issue: cite this request\'s log, test, screenshot, '
                                       'browser or native evidence. Code, docs and tickets do not prove an issue; nothing was created.')
        summary = _clean_content(summary, 255).replace('\n', ' ').strip()
        text = _clean_content(description)
        named = policies.requested_environments(environment) if environment else ()
        if environment and not named:
            raise AtlassianActionError('environment must be ' + org_profile.active().environment_names() + '.')
        matches = self.duplicates(project, summary, distinct_from)
        if matches:
            raise AtlassianActionError('A matching ticket already exists: ' + '; '.join(f'{key} "{title}" {self._url(key)}' for key, title in matches)
                                       + '. Acknowledge it with its link (comment the findings if useful); nothing was created. '
                                       'If you reviewed it and it is a different issue, pass it in distinct_from.')
        types = self._get(f'/rest/api/3/issue/createmeta/{project}/issuetypes', {'maxResults': 50})
        types = types.get('issueTypes', types.get('values', []))
        chosen = [item for item in types if isinstance(item, dict) and not item.get('subtask')
                  and policies.status_name(item.get('name')) == policies.status_name(issue_type)]
        if len(chosen) != 1:
            names = ', '.join(str(item.get('name')) for item in types if isinstance(item, dict) and not item.get('subtask'))[:300]
            raise AtlassianActionError(f'Unknown issue type for {project}. Available: {names}.')
        type_id = str(chosen[0].get('id'))
        meta = self._get(f'/rest/api/3/issue/createmeta/{project}/issuetypes/{type_id}', {'maxResults': 200})
        meta = {str(item.get('fieldId', item.get('key'))): item for item in meta.get('fields', meta.get('values', [])) if isinstance(item, dict)}
        extra = dict(fields or {})
        team = org_profile.active().owner_team_id   # atlassian.default_team_id, validated at start-up
        if 'team' not in extra and 'team' in field_specs() and team:
            extra['team'] = team
        # Fields the create screen lacks (for example story points or labels on a Story) are set right after creation
        # when they need no Jira choice list; they are validated now so nothing invalid is deferred.
        specs = field_specs()
        deferred = {name: value for name, value in extra.items()
                    if specs.get(name, ('', ''))[0] not in meta and name in specs and specs[name][1] in DEFERRABLE}
        deferred_expect = (self._plan(deferred, {specs[name][0]: {} for name in deferred}, {}, attribution_line,
                                      creating=True)[2] if deferred else {})
        extra = {name: value for name, value in extra.items() if name not in deferred}
        payload, _update, expect = self._plan(extra, meta, {}, attribution_line, creating=True) if extra else ({}, {}, {})
        lines = [text, '', 'Evidence:'] + [f'- {_safe_text(getattr(source, "title", ""), 200) or source.id}'
                                            + (f' {source.url}' if str(getattr(source, 'url', '')).startswith('https://') else '')
                                            for source in proof[:MAX_EVIDENCE]]
        if named:
            lines += ['', 'Environment: ' + named[0].name + (' (read-only)' if named[0].read_only else '')]
        payload.update({'project': {'key': project}, 'issuetype': {'id': type_id}, 'summary': summary,
                        'description': to_adf('\n'.join(lines), attribution_line)})
        expect.update(deferred_expect)
        expect.update({field: payload[field] for field in ('project', 'issuetype', 'summary', 'description')})
        missing = [item for field, item in meta.items() if item.get('required') and not item.get('hasDefaultValue')
                   and field not in payload and field not in ('reporter',)]
        if missing:
            detail = '; '.join(f'{item.get("name", "field")}' + (' (' + ', '.join(str(value.get('name', value.get('value', '')))
                               for value in item.get('allowedValues', [])[:8] if isinstance(value, dict)) + ')' if item.get('allowedValues') else '')
                               for item in missing[:6])
            raise AtlassianActionError(f'{issue_type} in {project} also requires: {detail}. Supply them in fields; nothing was created.')
        return project, {'fields': payload}, attribution_line, deferred, expect

    def create_issue(self, project, issue_type, summary, description, *, evidence, environment=None, fields=None, distinct_from=()):
        project, body, attribution_line, deferred, expect = self.build_create(project, issue_type, summary, description, evidence=evidence,
                                                                      environment=environment, fields=fields, distinct_from=distinct_from)
        title = body['fields']['summary']
        def write():
            created = self._write('POST', '/rest/api/3/issue', body)
            key = str(created.get('key', '')).upper()
            if not ISSUE.fullmatch(key):
                raise WriteFailed('The issue was created but its key was not returned; check the project.', 200)
            self.allowed_keys = {key}       # the follow-up edit and reviewer comment touch only the new issue
            notes = [self._mention_comment(key)]
            if deferred:
                note, deferred_expect = self._set_after_create(key, deferred)
                expect.update(deferred_expect)
                notes.append(note)
            return key, '; '.join(notes)
        key, note = self._perform('jira_create', f'{project}/{title}', write)
        try:
            verification = self._verify(self._issue(key, ','.join(expect)), expect)
            if verification == 'fields_verified':
                verification = 'created'
        except AtlassianActionError:
            verification = 'unverified: re-fetch failed'
        return self._receipt('jira_create', key, f'{key} {title}'[:180], self._url(key), 'created', attribution_line,
                             verification, f'new {issue_type} in {project}; {note}')

    def _set_after_create(self, key, deferred):
        """Fields absent from the create screen, set on the new issue; failure is reported, not raised."""
        try:
            _key, _issue, body, expect, _attribution = self.build_update(key, deferred)
            if body:
                self._write('PUT', f'/rest/api/3/issue/{key}', body)
            return 'deferred write accepted: ' + ', '.join(sorted(deferred)), expect
        except AtlassianActionError:
            return 'ALARM: deferred write unconfirmed: ' + ', '.join(sorted(deferred)), {}

    def _mention_comment(self, key):
        """Tag the configured people (atlassian.new_ticket_mentions) on every new ticket; failure is reported, not raised."""
        people = org_profile.active().new_ticket_mentions
        content = []
        for account, name in people[:4]:
            if isinstance(account, str) and ACCOUNT_ID.fullmatch(account) and isinstance(name, str):
                content += [{'type': 'mention', 'attrs': {'id': account, 'text': '@' + name[:80]}}, {'type': 'text', 'text': ' '}]
        content.append({'type': 'text', 'text': policies.NEW_TICKET_NOTE})
        try:
            self._write('POST', f'/rest/api/3/issue/{key}/comment',
                        {'body': {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': content}]}})
            return 'reviewers tagged'
        except AtlassianActionError:
            return 'ALARM: reviewer tag comment failed'


def adf_text(value):
    """Plain text of an ADF node, for append and attribution checks."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return (value.get('text') if isinstance(value.get('text'), str) else '') + ''.join(adf_text(item) for item in value.get('content') or ())
    if isinstance(value, list):
        return ''.join(adf_text(item) for item in value)
    return ''


def call_tool(broker, name, arguments):
    """Broker dispatch for the Jira issue tools; refusals return as tool errors."""
    actions = JiraIssueActions(broker.knowledge, session=broker.action_session, requester=broker.requester,
                               writer=getattr(broker.knowledge, 'atlassian_writer', None),
                               allowed_keys=set() if name == 'create_jira_issue' else None)
    if name == 'read_jira_issue_history':
        try:
            return broker._emit(sources=[actions.issue_history(arguments['issue_key'])])
        except AtlassianActionError as error:
            return broker._error(str(error))
    try:
        if name == 'update_jira_issue':
            source = actions.update_issue(arguments['issue_key'], arguments['fields'])
        elif name == 'transition_jira_issue':
            source = actions.transition_issue(arguments['issue_key'], arguments['transition'])
        elif name == 'move_jira_issue_sprint':
            source = actions.change_sprint(arguments['issue_key'], arguments['action'], arguments.get('sprint_id'))
        else:
            identifiers = arguments['evidence_source_ids']
            known = {item.id: item for item in list(broker.sources) + list(getattr(broker.action_session, 'receipts', ()) or ())}
            if not isinstance(identifiers, list) or not identifiers or any(item not in known for item in identifiers):
                return broker._error('evidence_source_ids must name sources returned in this request; nothing was created.')
            source = actions.create_issue(arguments['project'], arguments['issue_type'], arguments['summary'], arguments['description'],
                                          evidence=[known[item] for item in dict.fromkeys(identifiers)],
                                          environment=arguments.get('environment'), fields=arguments.get('fields'),
                                          distinct_from=arguments.get('distinct_from', ()))
    except AtlassianActionError as error:
        return broker._error(str(error))
    alarm = {'alarm': 'Post-write verification found a problem; report it to the requester.'} if 'ALARM' in source.text else {}
    return broker._emit(sources=[source], **alarm)
