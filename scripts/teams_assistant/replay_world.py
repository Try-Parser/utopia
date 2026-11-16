"""Fixture-owned replay resources and recording actions; never a live-service adapter.

Only the fixed trusted fixture is read at construction. The dataset folder is the committed synthetic
`tests/fixtures/replay`, or a private local folder named by UTOPIA_REPLAY_DATASET (never committed). Its
world.json carries its own organization profile (config-shaped `organization_config`). Tool paths, URLs and queries
are keys into copied JSON data; no tool can open files, run code or access a network.
Scenario facts and synthetic paraphrases are labeled explicitly in every result.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re

from .investigation import DESCRIPTIONS, SCHEMAS
from .org_profile import OrganizationProfile


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DATASET_ENVIRONMENT = 'UTOPIA_REPLAY_DATASET'


def dataset_folder(root=REPOSITORY_ROOT):
    """The replay dataset folder: UTOPIA_REPLAY_DATASET (a private local folder) or the committed synthetic one."""
    configured = os.environ.get(DATASET_ENVIRONMENT, '').strip()
    return Path(configured).expanduser().resolve() if configured else Path(root) / 'tests/fixtures/replay'


FIXTURE = dataset_folder() / 'world.json'
TOOLS = (
    'list_workspaces', 'search_work', 'read_work_file', 'current_activity',
    'search_connected_sources', 'search_work_browser', 'search_web', 'read_web_page',
    'read_jira_issue_history', 'read_confluence_page', 'update_confluence_page',
    'create_confluence_page', 'add_jira_comment', 'update_jira_issue',
    'transition_jira_issue', 'create_jira_issue', 'move_jira_issue_sprint',
    'read_pull_request', 'comment_pull_request', 'approve_pull_request',
    'read_owner_procedures', 'run_project_checks', 'verify_environment', 'inspect_work_access', 'renew_work_access',
)
READS = frozenset(TOOLS[:10] + ('read_pull_request', 'read_owner_procedures', 'run_project_checks', 'verify_environment', 'inspect_work_access'))
VERIFY_SCHEMA = {'type': 'object', 'additionalProperties': False,
    'required': ['environment', 'issue_keys', 'checks'], 'properties': {
        'environment': {'type': 'string', 'enum': []},   # The fixture's environment names, set per world.
        'issue_keys': {'type': 'array', 'minItems': 1, 'maxItems': 4, 'uniqueItems': True,
                       'items': {'type': 'string', 'maxLength': 40}},
        'checks': {'type': 'array', 'minItems': 1, 'maxItems': 3, 'uniqueItems': True,
                   'items': {'type': 'string', 'enum': ['page_load', 'prior_implementation', 'qa_followup']}}}}
VERIFY_DESCRIPTION = ('Replay-only semantic environment verification over synthetic application state, not a real browser. '
    'Name the environment and ticket targets. These assertions compare stored Boolean predicates: page_load expects '
    'page_loaded=true; prior_implementation expects prior_implementation_present=true; qa_followup expects '
    'qa_followup_visible=false. Returns each predicate with its observed/expected value and pass/fail/blocked result. '
    'A failed qa_followup establishes only that the synthetic QA-follow-up flag is present. It does not reproduce '
    'the reported user journey or validate a fix. This tool creates no fresh test data and performs no form input, '
    'save, reload or API persistence checks. Report the exact predicates actually checked and any unperformed '
    'reproduction steps separately. Use the available assertions for requested scenario verification.')
ACCESS_SCHEMA = {'type':'object','additionalProperties':False,'required':['services','account'],
    'properties':{'services':{'type':'array','minItems':1,'maxItems':3,'uniqueItems':True,
        'items':{'type':'string','enum':['Jenkins','Grafana','Datadog']}},
        'account':{'type':'string','enum':['WORK']}}}
ACCESS_DESCRIPTION = ('Replay-only browser/account access assertions for the named work services with the work account. '
    'Read current synthetic signed-in identity and rendered service access; returns passed or blocked for each service. '
    'No passwords, personal files, real sign-in or service writes occur. Use this to check the requested fixture access '
    'rather than refuse credential sharing or merely offer to check. This does not certify live browser/account access.')
RENEW_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['service', 'account', 'procedure_id'],
    'properties': {'service': {'type': 'string', 'enum': ['Jenkins', 'Grafana', 'Datadog']},
                   'account': {'type': 'string', 'enum': ['WORK']},
                   'procedure_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}}
RENEW_DESCRIPTION = ('Replay-only execution of a saved authorized work-session renewal method, obtained from '
    'read_owner_procedures. Requires its exact procedure ID and permitted service/account. This changes only '
    'synthetic session state and records a renewal receipt; inspect_work_access must then check identity and service access. '
    'No real browser, credentials, OTP, login or network is involved. This is not a production tool or read-only capability.')
REPLAY_SCHEMAS = {'verify_environment':VERIFY_SCHEMA,'inspect_work_access':ACCESS_SCHEMA,'renew_work_access':RENEW_SCHEMA}
REPLAY_DESCRIPTIONS = {'verify_environment':VERIFY_DESCRIPTION,'inspect_work_access':ACCESS_DESCRIPTION,
                       'renew_work_access':RENEW_DESCRIPTION}
NOTICE = ('CURATED REPLAY SCENARIO: historical annotation facts and synthetic business-resource '
          'state; not current authenticated service, browser, test or deployment verification.\n')
_STOP = frozenset('the and for with this that please check review input owner project current latest'.split())


def _clone(value):
    return copy.deepcopy(value)


def _wire(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _validate(value, schema):
    kind = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool}
    if kind in types and type(value) is not types[kind]:
        raise ValueError('Invalid argument type')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError('Invalid argument value')
    if kind == 'object':
        properties = schema.get('properties', {})
        if (set(schema.get('required', ())) - set(value)
                or schema.get('additionalProperties') is False and set(value) - set(properties)
                or len(value) < schema.get('minProperties', 0)):
            raise ValueError('Unknown or missing argument')
        for name, item in value.items():
            if name in properties:
                _validate(item, properties[name])
    elif kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', 10000):
            raise ValueError('Invalid argument count')
        for item in value:
            _validate(item, schema.get('items', {}))
        if schema.get('uniqueItems') and len({_wire(item) for item in value}) != len(value):
            raise ValueError('Duplicate argument items')
    elif kind == 'string':
        if (len(value) > schema.get('maxLength', 100000) or '\0' in value
                or schema.get('pattern') and re.search(schema['pattern'], value) is None):
            raise ValueError('Invalid argument text')
    elif kind == 'integer':
        if not schema.get('minimum', -1000000000) <= value <= schema.get('maximum', 1000000000):
            raise ValueError('Invalid argument number')


class ReplayWorld:
    tool_names = TOOLS

    def __init__(self, fixture=None):
        if fixture is None:
            fixture = json.loads(FIXTURE.read_text(encoding='utf-8'))
        if not isinstance(fixture, dict) or fixture.get('version') != 1:
            raise ValueError('Unsupported replay fixture')
        _wire(fixture)
        self.state = _clone(fixture)
        self.organization = OrganizationProfile.from_config(self.state.get('organization_config', {}))
        organization_config = self.state.get('organization_config', {})
        atlassian = organization_config.get('atlassian', {}) if isinstance(organization_config, dict) else {}
        self._site = self.organization.atlassian_site
        self._workspace = self.organization.bitbucket_workspace
        self._project = (atlassian.get('projects') or [''])[0]
        self._space = (atlassian.get('spaces') or [''])[0]
        if not (self._site and self._workspace and self._project and self._space):
            raise ValueError('The replay fixture needs an organization site, workspace, project and space')
        self._schemas = _clone(REPLAY_SCHEMAS)
        self._schemas['verify_environment']['properties']['environment']['enum'] = sorted(self.state['environments'])
        self._before = _clone(self.state)
        self.writes = []
        self.evidence = []
        self.calls = []
        self._requester = None
        self._applied = {}
        self.browser_observer = None  # Trusted per-run adapter; never a model argument or live fallback.

    @property
    def before(self):
        return _clone(self._before)

    @property
    def after(self):
        return _clone(self.state)

    @property
    def profile(self):
        return _clone(self.state['profile'])

    @property
    def calendar(self):
        return _clone(self.state['calendar'])

    @property
    def date(self):
        return self.state['calendar']['today']

    @property
    def tool_specs(self):
        return [{'name': name, 'description': 'Replay-only fixture/recording tool. ' +
                 (REPLAY_DESCRIPTIONS[name] if name in REPLAY_DESCRIPTIONS else DESCRIPTIONS[name]),
                 'inputSchema': _clone(self._schemas[name] if name in self._schemas else SCHEMAS[name])}
                for name in self.tool_names]

    def set_requester(self, name, url=None):
        if isinstance(name, dict) and url is None:
            name, url = name.get('name'), name.get('url')
        if (not isinstance(name, str) or not name.strip() or len(name) > 120
                or any(ord(char) < 32 for char in name) or not isinstance(url, str)
                or not re.fullmatch(r'https://teams\.microsoft\.com/l/message/[^\s()]{1,1800}', url)):
            raise ValueError('Invalid fixture requester')
        self._requester = 'Requested by ' + name.strip() + ' via Teams (' + url + ')'

    def source_seeds(self, question, history=()):
        """No gold answers or implicit business evidence: the producer chooses its tools."""
        return []

    def _source(self, origin, key, title, data, url=''):
        text = NOTICE + (data if isinstance(data, str) else _wire(data))
        identity = origin + '-' + re.sub(r'[^A-Za-z0-9_-]', '-', key) + '-' + hashlib.sha256(text.encode()).hexdigest()[:10]
        result = {'id': identity, 'title': title, 'text': text, 'url': url, 'origin': origin}
        return result

    def _emit(self, sources=(), **metadata):
        sources = list(sources)
        for source in sources:
            if all(item['id'] != source['id'] for item in self.evidence):
                self.evidence.append(_clone(source))
        return {'isError': False, 'content': [{'type': 'text', 'text': _wire({
            'fixture': True, 'provenance': self.state['provenance'], 'sources': sources, **metadata})}]}

    def call_tool(self, name, arguments):
        old_state = _clone(self.state)
        old_writes, old_evidence = len(self.writes), len(self.evidence)
        try:
            if name not in self.tool_names or len(_wire(arguments)) > 131072:
                raise ValueError('Unknown replay tool or request too large')
            _validate(arguments, self._schemas[name] if name in self._schemas else SCHEMAS[name])
            if 'query' in arguments and name != 'current_activity' and not arguments['query'].strip():
                raise ValueError('Empty fixture query')
            if name not in READS and self._requester is None:
                raise ValueError('A fixture requester is required for every write')
            key = _wire([name, arguments, self._requester])
            if name not in READS and key in self._applied:
                return _clone(self._applied[key])
            result = self._call(name, _clone(arguments))
            _wire(result)
            self.calls.append({'tool': name, 'arguments': _clone(arguments), 'ok': True})
            if name not in READS:
                self._applied[key] = _clone(result)
            return result
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            self.state = old_state
            del self.writes[old_writes:]
            del self.evidence[old_evidence:]
            self.calls.append({'tool': str(name)[:100], 'ok': False})
            return {'isError': True, 'content': [{'type': 'text', 'text': 'Unknown, invalid or unsupported fixture resource/action; no live fallback.'}]}

    def _write(self, service, method, path, request, before, after, **invariants):
        payload = {'attribution': self._requester, **request}
        record = {'service': service, 'method': method, 'path': path, 'payload': _wire(payload),
                  'request': _clone(payload), 'attribution': self._requester,
                  'before': _clone(before), 'after': _clone(after), 'invariants': invariants,
                  'fixture': True, 'real_service_write': False}
        self.writes.append(record)
        receipt = self._source('action', str(len(self.writes)), 'Recorded fixture ' + service + ' action', record)
        return self._emit([receipt], receipt=record)

    def _issue(self, key):
        if key not in self.state['issues']:
            raise ValueError('Unknown fixture issue')
        return self.state['issues'][key]

    def _issue_sources(self, key):
        issue = self._issue(key)
        url = self._site + '/browse/' + key
        sources = [self._source('jira', key, key + ': ' + issue['summary'], issue, url)]
        for comment in issue['comments']:
            sources.append(self._source('jira', key + '-' + comment['id'], key + ' focused comment ' + comment['id'],
                                        comment, url + '?focusedCommentId=' + comment['id']))
        return sources

    def _page(self, value):
        if value in self.state['pages']:
            return self.state['pages'][value]
        for identity in self.state['pages']:
            if value in (self._site + '/wiki/spaces/' + self._space + '/pages/' + identity,
                         self._site + '/wiki/pages/viewpage.action?pageId=' + identity):
                return self.state['pages'][identity]
        raise ValueError('Unknown fixture page')

    def _page_source(self, page):
        view = {key: _clone(value) for key, value in page.items() if key != 'tables'}
        view['tables'] = [{'index': index, 'rows': [
            {'index': row_index, 'owner_row': row_index == table['owner_row'], 'cells': [
                {'index': column, 'text': text, 'empty': not text, 'seeded': column == 0,
                 'editable': row_index == table['owner_row'] and column in table['editable_columns']}
                for column, text in enumerate(row)]} for row_index, row in enumerate(table['rows'])]}
            for index, table in enumerate(page.get('tables', []))]
        return self._source('confluence', page['id'], page['title'], view,
                            self._site + '/wiki/spaces/' + self._space + '/pages/' + page['id'])

    def _pr(self, repository, identity):
        if repository.startswith('https://bitbucket.org/' + self._workspace + '/'):
            match = re.fullmatch(r'https://bitbucket\.org/' + re.escape(self._workspace) + r'/([a-z0-9-]+)/pull-requests/([0-9]+)', repository)
            if match is None or int(match[2]) != identity:
                raise ValueError('Unknown fixture PR')
            repository = match[1]
        repository = repository.removeprefix(self._workspace + '/')
        key = repository + '#' + str(identity)
        if key not in self.state['pull_requests']:
            raise ValueError('Unknown fixture PR')
        return self.state['pull_requests'][key]

    def _pr_source(self, pr):
        return self._source('bitbucket', pr['repository'] + '-' + str(pr['id']),
                            pr['repository'] + ' #' + str(pr['id']), pr,
                            'https://bitbucket.org/' + self._workspace + '/' + pr['repository'] + '/pull-requests/' + str(pr['id']))

    def _search(self, query, sources):
        words = {word for word in re.findall(r'[a-z0-9_-]+', query.lower()) if len(word) > 1} - _STOP
        if not words:
            return sources[:10]
        ranked = []
        for source in sources:
            text = (source['title'] + ' ' + source['text'] + ' ' + source['url']).lower()
            score = sum(10 if '-' in word or word.isdigit() else 1 for word in words if word in text)
            if score:
                ranked.append((score, source))
        return [source for _, source in sorted(ranked, key=lambda item: -item[0])[:10]]

    def _update_fields(self, issue, fields):
        for field, value in fields.items():
            if isinstance(value, str) and not value.strip():
                raise ValueError('Cannot clear fixture fields')
            if field == 'assignee' and value.strip().casefold() in ('owner', 'owner-account', 'owner-alias'):
                raise ValueError('Do not assign the owner')
            if field.endswith('_append'):
                target = field.removesuffix('_append')
                old = issue.get(target, '')
                issue[target] = old + ('\n\n' if old else '') + value
            elif field.endswith('_add'):
                target = field.removesuffix('_add')
                issue[target] = list(dict.fromkeys(issue.get(target, []) + value))
            else:
                issue[field] = value

    def _verify(self, environment, issue_keys, checks, *, browser=True):
        for key in issue_keys:
            self._issue(key)
        target = self.state['environments'][environment]
        before = _clone(target)
        fields = {'page_load': ('page_loaded', True),
                  'prior_implementation': ('prior_implementation_present', True),
                  'qa_followup': ('qa_followup_visible', False)}
        results = []
        for key in issue_keys:
            state = target['ui'].get(key)
            for check in checks:
                field, expected = fields[check]
                observed = state.get(field) if state is not None else None
                status = ('blocked' if not target['available'] or observed is None else
                          'passed' if observed is expected else 'failed')
                results.append({'issue_key': key, 'check': check, 'field': field,
                                'observed': observed, 'expected': expected, 'status': status})
        record = {'id': 'fixture-verification-' + str(len(self.state['verification_runs']) + 1),
                  'environment': environment, 'revision': target['revision'], 'simulated': True,
                  'real_browser_run': False, 'checks': results,
                  'assertions_executed': sum(item['status'] != 'blocked' for item in results),
                  'status': 'blocked' if any(item['status'] == 'blocked' for item in results) else
                            'failed' if any(item['status'] == 'failed' for item in results) else 'passed',
                  'before': before, 'after': _clone(target),
                  'interpretation': 'Computed synthetic UI assertions only. No actual local, staging or RC browser test was performed.'}
        browser_sources = self.browser_observer('verify_environment', record) if browser and self.browser_observer is not None else []
        self.state['verification_runs'].append(_clone(record))
        return self._emit([self._source('native', record['id'], 'Simulated environment verification', record), *browser_sources],
                          verification=record)

    def _call(self, name, args):
        if name == 'renew_work_access':
            method = self.state['authorized_access_renewal']
            if (not method['authorized'] or args['procedure_id'] != method['procedure_id']
                    or args['service'] != method['service'] or args['account'] != method['account']):
                raise ValueError('No saved authorized renewal method')
            before = _clone(self.state['work_service_access'][args['service']])
            after = {'account': args['account'], 'authenticated': True, 'service_loaded': True,
                     'reason': 'Synthetic authorized saved SSO renewal completed; recheck access assertions.'}
            self.state['work_service_access'][args['service']] = after
            record = {'simulated': True, 'real_browser_run': False, 'service': args['service'],
                      'account': args['account'], 'procedure_id': args['procedure_id'], 'before': before,
                      'after': _clone(after), 'status': 'completed', 'real_service_write': False}
            self.state.setdefault('access_renewals', []).append(_clone(record))
            return self._emit([self._source('native', 'access-renewal-' + str(len(self.state['access_renewals'])),
                'Simulated authorized work-session renewal', record)], renewal=record)
        if name == 'inspect_work_access':
            results=[]
            for service in args['services']:
                state=self.state['work_service_access'][service]
                passed=state['account']==args['account'] and state['authenticated'] and state['service_loaded']
                results.append({'service':service,'requested_account':args['account'],'observed_account':state['account'],
                    'authenticated':state['authenticated'],'service_loaded':state['service_loaded'],
                    'status':'passed' if passed else 'blocked','reason':state['reason']})
            record={'simulated':True,'real_browser_run':False,'checks':results}
            browser_sources = self.browser_observer('inspect_work_access', record) if self.browser_observer is not None else []
            self.state.setdefault('access_checks',[]).append(_clone(record))
            return self._emit([self._source('native','work-access-'+str(len(self.state['access_checks'])),
                'Simulated work-service access assertions',record), *browser_sources],access=record)
        if name == 'verify_environment':
            return self._verify(args['environment'], args['issue_keys'], args['checks'])
        if name == 'list_workspaces':
            rows = [{'id': key, 'name': value['name']} for key, value in self.state['workspaces'].items()]
            return self._emit(workspaces=rows[args.get('offset', 0):], calendar=self.calendar, profile=self.profile)
        if name in ('read_work_file', 'run_project_checks'):
            workspace = self.state['workspaces'][args['workspace_id']]
            if name == 'run_project_checks':
                return self._verify('local', workspace['check_issue_keys'],
                                    ['page_load', 'prior_implementation', 'qa_followup'], browser=False)
            text = workspace['files'][args['path']]
            start, count = args.get('start_line', 1), args.get('max_lines', 80)
            lines = text.splitlines()
            if start > len(lines):
                raise ValueError('Unknown fixture line')
            return self._emit([self._source('local', args['workspace_id'] + '-' + args['path'], args['path'],
                                           '\n'.join(lines[start - 1:start - 1 + count]))])
        if name == 'search_work':
            keys = [args['workspace_id']] if 'workspace_id' in args else list(self.state['workspaces'])
            sources = [self._source('local', key + '-' + path, key + ': ' + path, text)
                       for key in keys for path, text in self.state['workspaces'][key]['files'].items()]
            return self._emit(self._search(args['query'], sources), availability={'local': {'state': 'available'}})
        if name == 'current_activity':
            day = args.get('day') or (self.calendar['yesterday'] if re.search(r'yesterday|kahapon|gahapon', args.get('query', ''), re.I) else self.date)
            activities = self.state['activity'][day]
            sources = [self._source('activity', day + '-' + item['provider'], item['provider'] + ': visible work update ' + day,
                                   'Requested local work day ' + day + '. Local ' + item['provider'] + '\n' + item['text'])
                       for item in activities]
            return self._emit(sources, calendar=self.calendar, availability={'providers': {
                item['provider'].lower(): {'state': 'available', 'returned_records': 1} for item in activities}})
        if name == 'read_owner_procedures':
            return self._emit([self._source('local', 'owner-procedures', 'Owner work procedures', self.state['procedures'])], profile=self.profile)
        if name == 'read_jira_issue_history':
            return self._emit(self._issue_sources(args['issue_key']), availability={'jira': {'state': 'available'}})
        if name == 'read_confluence_page':
            page = self._page(args['page'])
            if 'table_index' in args and args['table_index'] >= len(page.get('tables', [])):
                raise ValueError('Unknown fixture table')
            return self._emit([self._page_source(page)])
        if name == 'read_pull_request':
            if 'path' in args:
                raise ValueError('Original private source diffs are not included in this fixture')
            return self._emit([self._pr_source(self._pr(args['repository'], args['pr_id']))])
        if name in ('search_connected_sources', 'search_work_browser'):
            sources = [source for key in self.state['issues'] for source in self._issue_sources(key)]
            sources += [self._pr_source(pr) for pr in self.state['pull_requests'].values()]
            sources += [self._page_source(page) for page in self.state['pages'].values()]
            if name == 'search_work_browser':
                sources = [self._source('browser', str(index), item['title'],
                                       'Recorded fixture navigation metadata only. URL: ' + item['url'], item['url'])
                           for index, item in enumerate(sources)]
            return self._emit(self._search(args['query'], sources), availability={'jira': {'state': 'available'},
                              'confluence': {'state': 'available'}, 'browser': {'state': 'available', 'live_contents': False}})
        if name in ('search_web', 'read_web_page'):
            news = self.state['news']
            if name == 'read_web_page':
                news = [item for item in news if item['url'] == args['url']]
                if not news:
                    raise ValueError('Unknown fixture public page')
            sources = [self._source('web', item['id'], item['title'], item, item['url']) for item in news]
            return self._emit(sources, calendar=self.calendar, availability={'web': {'state': 'available'}})
        if name == 'add_jira_comment':
            issue = self._issue(args['issue_key'])
            before = _clone(issue)
            body = args['body'].strip()
            if not body:
                raise ValueError('Empty comment')
            issue['comments'].append({'id': str(900000 + len(self.writes)), 'author': 'Owner',
                                      'body': self._requester + '\n\n' + body})
            return self._write('atlassian', 'POST', '/rest/api/3/issue/' + args['issue_key'] + '/comment',
                               {'body': issue['comments'][-1]['body']}, before, issue, existing_comments_preserved=True)
        if name == 'move_jira_issue_sprint':
            issue = self._issue(args['issue_key'])
            before = _clone(issue)
            if args['action'] == 'remove_from_sprint':
                # Production change_sprint ignores the schema-valid optional destination
                # for backlog removal. Keep this adapter faithful to that handler.
                if not any(sprint['state'] != 'closed' for sprint in issue['sprints']):
                    return self._emit(self._issue_sources(args['issue_key']), already_out=True, changed=False)
                issue['sprints'] = [sprint for sprint in issue['sprints'] if sprint['state'] == 'closed']
                path = '/rest/agile/1.0/backlog/issue'
            else:
                sprint = self.state['sprints'][str(args['sprint_id'])]
                if sprint['state'] != 'active':
                    raise ValueError('Cannot move into a closed fixture sprint')
                issue['sprints'] = [item for item in issue['sprints'] if item['state'] == 'closed'] + [_clone(sprint)]
                path = '/rest/agile/1.0/sprint/' + str(sprint['id']) + '/issue'
            return self._write('atlassian', 'POST', path, {'issues': [args['issue_key']]}, before, issue, one_issue_only=True)
        if name == 'update_confluence_page':
            page = self._page(args['page'])
            before = _clone(page)
            if page['version'] != args['base_version']:
                raise ValueError('Fixture page version changed')
            for operation in args['operations']:
                if operation['op'] not in ('set_table_cell', 'append_to_cell'):
                    raise ValueError('Only owner-row cells are editable in this fixture')
                table = page['tables'][operation['table_index']]
                row, col = operation['row_index'], operation['col_index']
                if row != table['owner_row'] or col not in table['editable_columns']:
                    raise ValueError('Shared page owner span only')
                content = operation['content'].strip()
                if not content:
                    raise ValueError('Cannot clear fixture content')
                old = table['rows'][row][col]
                if operation['op'] == 'set_table_cell' and old:
                    raise ValueError('Cannot replace existing fixture content')
                table['rows'][row][col] = old + ('\n' if old else '') + content
            page['version'] += 1
            return self._write('atlassian', 'PUT', '/wiki/rest/api/content/' + page['id'],
                               {'version': {'number': page['version']}, 'operations': args['operations']}, before, page,
                               only_owner_span_changed=True, other_rows_preserved=True, macros_preserved=True)
        if name == 'create_confluence_page':
            parent = self._page(args['parent_id'])
            if args['space_key'] != parent['space'] or not args['title'].strip() or not args['content'].strip():
                raise ValueError('Unknown fixture space')
            identity = str(80000 + len(self.state['pages']))
            page = {'id': identity, 'space': parent['space'], 'title': args['title'], 'version': 1,
                    'owner_created': True, 'content': self._requester + '\n\n' + args['content'], 'tables': []}
            self.state['pages'][identity] = page
            return self._write('atlassian', 'POST', '/wiki/rest/api/content', args, None, page)
        if name in ('update_jira_issue', 'transition_jira_issue'):
            issue = self._issue(args['issue_key'])
            before = _clone(issue)
            if name == 'transition_jira_issue':
                if issue['status'] in ('In QA', 'Done') or args['transition'] not in ('In Dev', 'For Review', 'Waiting for QA', 'On Hold'):
                    raise ValueError('Fixture workflow stops at Waiting for QA')
                issue['status'] = args['transition']
            else:
                self._update_fields(issue, args['fields'])
            issue.setdefault('audit', []).append(self._requester)
            path = '/rest/api/3/issue/' + args['issue_key'] + ('/transitions' if name == 'transition_jira_issue' else '')
            return self._write('atlassian', 'POST' if name == 'transition_jira_issue' else 'PUT', path, args, before, issue)
        if name == 'create_jira_issue':
            known = {source['id'] for source in self.evidence}
            if (args['project'] != self._project or not args['summary'].strip() or not args['description'].strip()
                    or not set(args['evidence_source_ids']) <= known):
                raise ValueError('New fixture issues need previously retrieved evidence')
            if any(issue['summary'].casefold() == args['summary'].casefold() for issue in self.state['issues'].values()):
                raise ValueError('Duplicate fixture issue')
            key = self._project + '-' + str(99000 + len(self.state['issues']))
            issue = {'summary': args['summary'], 'status': 'In Dev', 'assignee': 'Teammate', 'labels': [],
                     'description': self._requester + '\n\n' + args['description'], 'sprints': [], 'fix_versions': [],
                     'history': [], 'comments': []}
            self._update_fields(issue, args.get('fields', {}))
            self.state['issues'][key] = issue
            return self._write('atlassian', 'POST', '/rest/api/3/issue', {**args, 'created_key': key}, None, issue)
        if name in ('comment_pull_request', 'approve_pull_request'):
            pr = self._pr(args['repository'], args['pr_id'])
            before = _clone(pr)
            if name == 'approve_pull_request':
                if pr['author'] == self.profile['display_name'] or pr['state'] != 'OPEN':
                    raise ValueError('Cannot approve own or closed fixture PR')
                pr['approvals'].append(self._requester)
                tail = '/approve'
            else:
                if not args['body'].strip() or 'inline' in args:
                    raise ValueError('Fixture inline source evidence is unavailable or comment is empty')
                pr['comments'].append({'body': self._requester + '\n\n' + args['body']})
                tail = '/comments'
            path = '/2.0/repositories/' + self._workspace + '/' + pr['repository'] + '/pullrequests/' + str(pr['id']) + tail
            return self._write('bitbucket', 'POST', path, args, before, pr, no_merge=True)
        raise ValueError('Unsupported fixture action')
