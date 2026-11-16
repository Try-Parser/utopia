"""Parent-owned CloudWatch reads and receipted Jenkins builds.

Only typed service operations are exposed. Account material stays in this
process, and the existing action ledger reserves a Jenkins POST before it runs.
"""
import base64
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import org_profile
from .behavior import reply_behavior
from .connections import ConnectionDoctor, ConnectionDoctorError, ConnectionSettings, mcp_server_definition
from .datadog import _message
from .knowledge import Source
from .jenkins_parameters import definition_fingerprint, parameter_text
from .native_guard import MAX_BODY_CHARS, GuardRefusal, attribution as requester_attribution, validate_delivery
from .owned_process import owned_process
from .privacy import contains_sensitive_material, contains_sensitive_configuration


READ_TOOLS = ('read_cloudwatch_log_groups', 'search_cloudwatch_logs', 'read_jenkins_job', 'read_jenkins_build')
WRITE_TOOLS = ('start_jenkins_build', 'annotate_jenkins_build')
MAX_BYTES = 1024 * 1024
MAX_EVENTS = 20
MAX_WINDOW_MS = 7 * 86400 * 1000
REGION = re.compile(r'[a-z]{2,5}(?:-[a-z]+){1,2}-[1-9][0-9]?\Z')
GROUP = re.compile(r'[A-Za-z0-9_./#-]{1,512}\Z')


def _schema(properties, required):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


_job = {'type': 'string', 'maxLength': 605}
_region = {'type': 'string', 'maxLength': 40}
SCHEMAS = {
    'read_cloudwatch_log_groups': _schema({'region': _region, 'prefix': {'type': 'string', 'maxLength': 512}}, ('region',)),
    'search_cloudwatch_logs': _schema({'region': _region, 'group': {'type': 'string', 'maxLength': 512},
        'start_ms': {'type': 'integer', 'minimum': 0}, 'end_ms': {'type': 'integer', 'minimum': 1},
        'filter_pattern': {'type': 'string', 'maxLength': 1000}}, ('region', 'group', 'start_ms', 'end_ms')),
    'read_jenkins_job': _schema({'job': _job}, ('job',)),
    'start_jenkins_build': _schema({'job': _job, 'params': {'type': 'object', 'maxProperties': 50,
        'additionalProperties': {'type': ['string', 'integer', 'boolean']}}}, ('job', 'params')),
    'annotate_jenkins_build': _schema({'job': _job, 'queue_id': {'type': 'integer', 'minimum': 1}}, ('job', 'queue_id')),
    'read_jenkins_build': _schema({'job': _job, 'queue_id': {'type': 'integer', 'minimum': 1},
        'build_number': {'type': 'integer', 'minimum': 1}}, ('job',)),
}
DESCRIPTIONS = {
    'read_cloudwatch_log_groups': 'List at most 30 CloudWatch log groups in the named AWS region using the existing owner AWS profile. An actually expired session can renew through its saved account under current task admission. Pagination coverage is explicit; no arbitrary command or credentials are exposed.',
    'search_cloudwatch_logs': 'Read at most 20 CloudWatch events for the exact group, region and UTC epoch-millisecond time window (maximum seven days). Optional CloudWatch filter syntax is data, not a shell command. Sensitive payloads are withheld; truncated results never prove absence.',
    'read_jenkins_job': 'Read the named account-visible Jenkins pipeline and its parameter definitions/defaults using the existing parent account. Reads do not inherit the optional write-job scope. Use conversation and saved procedures to choose job and parameters.',
    'start_jenkins_build': 'Queue one explicitly requested account-visible, buildable Jenkins pipeline with validated parameters, within an explicit owner job scope when configured. A durable receipt prevents duplicate POSTs for the same request and parameters. Queued is not successful completion; use read_jenkins_build to follow the queue/build.',
    'annotate_jenkins_build': 'Verify requester provenance on exactly a build this assistant queued; when its build exists, append only the original trusted requester line to its build description and verify readback. No model-supplied attribution or description. This is a write and never runs inside read-only reconciliation. It does not trigger another build. A still-queued build reports provenance pending.',
    'read_jenkins_build': 'Read the exact account-visible Jenkins job queue item or build number. Supply exactly one of queue_id and build_number. Verify the queued task and resulting build identity; report running or the actual terminal result without triggering a build.',
}


class ServiceWorkflowError(ValueError):
    """Fixed public service failure; never raw transport or credential text."""
    def __init__(self, message, *, state='unavailable', uncertain=False):
        super().__init__(message)
        self.state, self.uncertain = state, uncertain


def _bounded_text(value, limit):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ServiceWorkflowError('The service returned invalid bounded text.')
    return value


def _safe(value, limit=200):
    value = _bounded_text(value, limit)
    if contains_sensitive_material(value) or contains_sensitive_configuration(value):
        return '[protected content withheld]'
    return value


def _aws_run(arguments):
    """Bound both pipes before buffering; terminate the owned process on overflow."""
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'USERPROFILE',
        'HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE') if key in os.environ}
    env.update({'AWS_PAGER': '', 'AWS_CLI_AUTO_PROMPT': 'off', 'NO_COLOR': '1'})
    outputs, overflow = [bytearray(), bytearray()], threading.Event()
    def read(pipe, target):
        while chunk := pipe.read(8192):
            if len(target) + len(chunk) > MAX_BYTES:
                overflow.set()
                break
            target.extend(chunk)
    threads, process = [], None
    try:
        with owned_process(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            for pipe, target in zip((process.stdout, process.stderr), outputs):
                thread = threading.Thread(target=read, args=(pipe, target), daemon=True)
                thread.start()
                threads.append(thread)
            deadline = time.monotonic() + 45
            while process.poll() is None:
                if overflow.is_set() or time.monotonic() >= deadline:
                    raise ServiceWorkflowError('The CloudWatch request exceeded its bounded runtime or output limit.')
                time.sleep(0.05)
        for thread in threads:
            thread.join(timeout=2)
        if overflow.is_set() or any(thread.is_alive() for thread in threads):
            raise ServiceWorkflowError('The CloudWatch request exceeded its output limit.')
        return subprocess.CompletedProcess(arguments, process.returncode, bytes(outputs[0]), bytes(outputs[1]))
    except (OSError, subprocess.SubprocessError):
        raise ServiceWorkflowError('The existing AWS CLI could not run.') from None
    finally:
        for thread in threads:
            thread.join(timeout=2)
        if process is not None:
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()


def _jenkins_transport(method, url, *, headers, body, timeout):
    """Inspect redirects without following them; never forward credentials."""
    from .graph import _NoRedirect
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        response = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ServiceWorkflowError('The Jenkins response exceeded its output limit.', uncertain=method == 'POST')
        return response.code, dict(response.headers), raw


class ServiceWorkflows:
    def __init__(self, config, private_dir, *, admission=None, read_admission=None, aws_runner=None, http=None, credentials=None, clock=None):
        self.config = config
        self.private_dir = Path(private_dir) if private_dir is not None else None
        self.preferences = reply_behavior(config)
        self.admission = admission
        self.read_admission = read_admission
        self.aws_runner = aws_runner or _aws_run
        self.http = http or _jenkins_transport
        self.credentials = credentials
        self.clock = clock or time.time

    def call(self, name, arguments, *, action_session=None, requester=None):
        if name not in SCHEMAS or not isinstance(arguments, dict):
            raise ServiceWorkflowError('The requested service operation is unavailable.')
        schema = SCHEMAS[name]
        if set(arguments) - set(schema['properties']) or set(schema['required']) - set(arguments):
            raise ServiceWorkflowError('The service operation has invalid arguments.')
        if name == 'read_cloudwatch_log_groups':
            return self.cloudwatch_groups(**arguments)
        if name == 'search_cloudwatch_logs':
            return self.cloudwatch_logs(**arguments)
        if name == 'read_jenkins_job':
            return self.jenkins_job(**arguments)
        if name == 'read_jenkins_build':
            return self.jenkins_status(**arguments)
        if name == 'annotate_jenkins_build':
            source = self.annotate_jenkins_build(**arguments, session=action_session)
            evidence = json.loads(source.text)
            metadata = {'availability': {'jenkins': {'state': 'available',
                'requester_provenance': evidence.get('requester_provenance', 'verified'),
                'cleanup_confirmed': evidence.get('cleanup_confirmed', True)}}}
            if evidence.get('cleanup_confirmed') is False:
                metadata['limitations'] = ['Requester provenance was verified, but owned-tab cleanup is unconfirmed. Do not trigger the build again.']
            return [source], metadata
        if requester is None:
            raise ServiceWorkflowError('The original requester identity is required for a pipeline build.')
        line = requester_attribution(requester.name, requester.message_url)
        source = self.start_jenkins_build(**arguments, session=action_session, attribution=line)
        receipt = json.loads(source.text)
        return [source], {'availability': {'jenkins': {'state': 'available', 'accepted': True,
            'cleanup_confirmed': receipt['cleanup_confirmed'], 'requester_provenance': 'pending'}},
            'next_step': 'Once this queue has a build number, use annotate_jenkins_build to verify original requester provenance. Queued is not complete.',
            **({'limitations': ['The build was queued, but owned-tab cleanup is unconfirmed. Do not trigger it again.']}
               if not receipt['cleanup_confirmed'] else {})}

    def _aws(self, region, operation, payload):
        if not isinstance(region, str) or not REGION.fullmatch(region):
            raise ServiceWorkflowError('Give a valid AWS region.')
        try:
            settings = ConnectionSettings.from_config(self.config)
            profile = settings.aws_profile or (mcp_server_definition(settings.aws_server, settings.workspace) or {}).get('aws_profile')
            if not isinstance(profile, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', profile):
                raise ServiceWorkflowError('No existing AWS profile is configured for CloudWatch.', state='unconfigured')
            # The model cannot select CLI arguments, command, profile or endpoint.
            arguments = [*settings.aws_command, 'logs', operation, '--profile', profile, '--region', region,
                         '--output', 'json', '--no-paginate', '--no-cli-pager', '--cli-input-json', json.dumps(payload)]
            for attempt in range(2):
                result = self.aws_runner(arguments)
                stdout = result.stdout.encode() if isinstance(result.stdout, str) else result.stdout or b''
                stderr = result.stderr.encode() if isinstance(result.stderr, str) else result.stderr or b''
                if len(stdout) > MAX_BYTES or len(stderr) > MAX_BYTES:
                    raise ServiceWorkflowError('The CloudWatch response exceeded its output limit.')
                if result.returncode:
                    expired = bool(re.search(rb'ExpiredToken|UnauthorizedSSOTokenError|Error loading SSO Token|TokenRetrievalError'
                        rb'|SSO.*(?:expired|invalid)|(?:token|SSO session).*(?:expired|could not be refreshed)', stderr, re.I))
                    if expired and attempt == 0:
                        self._renew_aws(settings, profile)
                        continue
                    if expired:
                        raise ServiceWorkflowError('The AWS session remained expired after one bounded renewal.', state='auth_required')
                    if re.search(rb'AccessDenied|UnauthorizedOperation|not authorized|UnauthorizedException', stderr, re.I):
                        raise ServiceWorkflowError('The current AWS account does not have permission for this CloudWatch read.', state='permissions_required')
                    raise ServiceWorkflowError('CloudWatch did not complete the requested read.')
                value = json.loads(stdout)
                if not isinstance(value, dict):
                    raise ValueError
                return value
        except ServiceWorkflowError:
            raise
        except (ConnectionDoctorError, OSError, ValueError, TypeError, AttributeError, RecursionError):
            raise ServiceWorkflowError('CloudWatch returned unavailable or invalid bounded evidence.') from None

    def _renew_aws(self, settings, profile):
        """Reuse the rate-limited connection doctor only after observed expiry."""
        if not callable(self.admission) or self.private_dir is None:
            raise ServiceWorkflowError('The existing AWS session is expired; renewal requires current task admission.', state='auth_required')
        try:
            self.admission()
        except Exception:
            raise ServiceWorkflowError('AWS session renewal requires the current authorized task.', state='auth_required') from None
        from .work_auth import AwsSessionConsent
        def no_legacy_browser(_prompt):
            raise ConnectionDoctorError('consent_browser', 'The legacy browser procedure is unavailable in this account flow.')
        try:
            consent = AwsSessionConsent(profile, settings.owner_email, admission=self.admission)
            doctor = ConnectionDoctor(replace(settings, aws_profile=profile), self.private_dir,
                aws_approval=consent.authorize, chrome=no_legacy_browser, status=lambda: {}, status_label='Parent account check')
            report = doctor.ensure([settings.aws_server])
        except ConnectionDoctorError as error:
            raise ServiceWorkflowError(str(error), state=error.state) from None
        result = report.get('connections', [{}])[0]
        if result.get('state') not in ('ok', 'reconnected'):
            detail = _safe(str(result.get('detail') or 'Existing-session device approval was not completed.'), 600)
            raise ServiceWorkflowError('The AWS session could not be renewed: ' + detail,
                                       state=str(result.get('state') or 'auth_required'))

    @staticmethod
    def _source(origin, title, value, url=''):
        text = json.dumps(value, ensure_ascii=True, separators=(',', ':'))
        if contains_sensitive_material(text) or contains_sensitive_configuration(text):
            raise ServiceWorkflowError('Protected service evidence was withheld.')
        identity = origin + '-' + hashlib.sha256((title + text).encode()).hexdigest()[:24]
        return Source(identity, title, text, url, origin)

    def cloudwatch_groups(self, region, prefix=''):
        if not isinstance(prefix, str) or prefix and not GROUP.fullmatch(prefix):
            raise ServiceWorkflowError('Give a valid CloudWatch log-group prefix.')
        payload = {'limit': 30, **({'logGroupNamePrefix': prefix} if prefix else {})}
        data = self._aws(region, 'describe-log-groups', payload)
        if not isinstance(data.get('logGroups'), list):
            raise ServiceWorkflowError('CloudWatch did not return a log-group listing.')
        groups = [_safe(item.get('logGroupName'), 512) for item in data['logGroups'][:30] if isinstance(item, dict)]
        value = {'region': region, 'groups': groups, 'partial': bool(data.get('nextToken')) or len(data['logGroups']) > 30}
        return [self._source('cloudwatch', 'CloudWatch log groups in ' + region, value)], {
            'availability': {'cloudwatch': {'state': 'available', 'partial': value['partial']}}}

    def cloudwatch_logs(self, region, group, start_ms, end_ms, filter_pattern=''):
        if not isinstance(group, str) or not GROUP.fullmatch(group):
            raise ServiceWorkflowError('Give an exact valid CloudWatch log group.')
        if (type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms
                or end_ms - start_ms > MAX_WINDOW_MS or end_ms > int(self.clock() * 1000) + 60000):
            raise ServiceWorkflowError('Give a bounded UTC log window of at most seven days, without future dates.')
        if (not isinstance(filter_pattern, str) or len(filter_pattern) > 1000 or '\x00' in filter_pattern
                or contains_sensitive_material(filter_pattern)):
            raise ServiceWorkflowError('The CloudWatch filter is invalid or contains protected material.')
        payload = {'logGroupName': group, 'startTime': start_ms, 'endTime': end_ms, 'limit': MAX_EVENTS,
                   **({'filterPattern': filter_pattern} if filter_pattern else {})}
        data = self._aws(region, 'filter-log-events', payload)
        if not isinstance(data.get('events'), list):
            raise ServiceWorkflowError('CloudWatch did not return log-event evidence.')
        events = []
        for item in data['events'][:MAX_EVENTS]:
            if not isinstance(item, dict) or type(item.get('timestamp')) is not int or not start_ms <= item['timestamp'] <= end_ms:
                raise ServiceWorkflowError('CloudWatch returned invalid or out-of-window log evidence.')
            message = _message(item.get('message'))
            if contains_sensitive_material(message) or contains_sensitive_configuration(message):
                message = '[protected content withheld]'
            events.append({'timestamp_ms': item['timestamp'], 'message': message})
        value = {'region': region, 'group': _safe(group, 512), 'start_ms': start_ms, 'end_ms': end_ms,
                 'events': events, 'partial': bool(data.get('nextToken')) or len(data['events']) > MAX_EVENTS,
                 'observed_at': datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()}
        return [self._source('cloudwatch', 'CloudWatch log evidence in ' + region, value)], {
            'availability': {'cloudwatch': {'state': 'available', 'partial': value['partial']}}}

    def _jenkins_connection(self):
        from .native_delivery import DeliveryError, read_credential_values
        section = self.config.get('jenkins') or {}
        origin = org_profile.active().jenkins_origin
        if not isinstance(section, dict) or set(section) - {'url', 'credential_file'}:
            raise ServiceWorkflowError('The Jenkins parent configuration is invalid.', state='unconfigured')
        try:
            if self.credentials is not None:
                values = self.credentials()
            else:
                credential_file = section.get('credential_file') or org_profile.active().delivery_credentials
                try:
                    values = read_credential_values(credential_file) if credential_file else {}
                except DeliveryError:
                    values = {}
                values = {key: os.environ.get(key) or values.get(key) for key in
                          ('JENKINS_URL', 'JENKINS_USER', 'JENKINS_USERNAME', 'JENKINS_API_TOKEN', 'JENKINS_TOKEN')}
            # The configured controller (jenkins.url) has a signed-in Chrome session in the owner's
            # release procedure. A missing API token is not missing access there.
            url = section.get('url') or values.get('JENKINS_URL') or origin
            user = values.get('JENKINS_USER') or values.get('JENKINS_USERNAME')
            token = values.get('JENKINS_API_TOKEN') or values.get('JENKINS_TOKEN')
            parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
            if (parsed is None or parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                    or parsed.query or parsed.fragment or parsed.port not in (None, 443)
                    or not re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*/?', parsed.path)
                    or any(part in ('.', '..') for part in parsed.path.split('/'))):
                raise ServiceWorkflowError('No valid HTTPS Jenkins controller is configured.', state='unconfigured')
            if (not isinstance(user, str) or not 1 <= len(user) <= 200 or ':' in user
                    or not isinstance(token, str) or not 1 <= len(token) <= 4096
                    or any(ord(c) < 33 or ord(c) > 126 for c in user + token)):
                if origin and url.rstrip('/') == origin:
                    return origin, None
                raise ServiceWorkflowError('No existing Jenkins API account is available.', state='auth_required')
            return url.rstrip('/'), 'Basic ' + base64.b64encode((user + ':' + token).encode()).decode()
        except ServiceWorkflowError:
            raise
        except (DeliveryError, OSError, ValueError, TypeError, AttributeError):
            raise ServiceWorkflowError('The existing Jenkins parent account is unavailable.', state='auth_required') from None

    def _job(self, job, params=None, *, write=False):
        try:
            preferences = self.preferences if write else {**self.preferences, 'native_jenkins_jobs': []}
            request = validate_delivery({'kind': 'jenkins_build', 'job': job, 'params': {} if params is None else params}, preferences)
        except GuardRefusal as error:
            raise ServiceWorkflowError(str(error), state='denied') from None
        if (contains_sensitive_material(job) or contains_sensitive_material(json.dumps(request['params']))
                or contains_sensitive_configuration(json.dumps(request['params']))):
            raise ServiceWorkflowError('Protected values cannot be used as model-supplied Jenkins parameters.')
        return request

    @staticmethod
    def _job_path(job):
        return ''.join('/job/' + urllib.parse.quote(part, safe='') for part in job.split('/'))

    def _jenkins(self, method, base, path, authorization, payload=None):
        headers = {'Accept': 'application/json'}
        if authorization is not None:
            headers['Authorization'] = authorization
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
            body = urllib.parse.urlencode(payload).encode()
        try:
            transport = self.http
            if authorization is None:
                from .work_browser_transport import JenkinsBrowserTransport
                transport = JenkinsBrowserTransport(admission=self.admission, read_admission=self.read_admission)
            status, response_headers, raw = transport(method, base + path, headers=headers, body=body, timeout=20)
            if type(status) is not int or not isinstance(response_headers, dict) or not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
                raise ValueError
            safe_annotation_redirect = (method == 'POST' and path.endswith('/submitDescription') and status in (302, 303)
                and urllib.parse.urljoin(base + path, str(response_headers.get('Location', response_headers.get('location', ''))))
                    == base + path[:-len('submitDescription')])
            # Browser manual redirects expose neither status nor Location. This
            # permits only the owned annotation caller to perform exact GET
            # readback; it is not confirmation of the metadata write.
            annotation_readback = (method == 'POST' and path.endswith('/submitDescription') and status == 0
                and response_headers.get('x-jenkins-annotation-readback') == 'required')
            if not 200 <= status < 300 and not safe_annotation_redirect and not annotation_readback:
                message = ('The current Jenkins session is not authenticated (HTTP 401).' if status == 401 else
                           'The current Jenkins account lacks permission for this operation (HTTP 403).' if status == 403 else
                           'Jenkins returned HTTP ' + str(status) + ' for the requested operation.')
                raise ServiceWorkflowError(message,
                    state='auth_required' if status == 401 else 'permissions_required' if status == 403 else 'unavailable',
                    uncertain=method == 'POST' and (status >= 500 or status in (408, 429) or 300 <= status < 400))
            # Build POSTs can return HTML as well as an empty body; only the
            # exact same-controller queue Location is authoritative there.
            value = json.loads(raw) if method != 'POST' and raw.strip() else {}
            if not isinstance(value, dict):
                raise ValueError
            return value, {key.lower(): value for key, value in response_headers.items()}
        except ServiceWorkflowError:
            raise
        except Exception as error:
            from .work_browser_policy import WorkBrowserError
            if isinstance(error, WorkBrowserError):
                raise ServiceWorkflowError('The existing Jenkins browser session could not confirm the operation.',
                    state='auth_required' if error.code == 'protected_control' else 'unavailable',
                    uncertain=method == 'POST' and error.effect_state != 'none') from None
            raise ServiceWorkflowError('Jenkins did not confirm the requested operation.', uncertain=method == 'POST') from None

    def _jenkins_job(self, job):
        self._job(job)
        base, authorization = self._jenkins_connection()
        value, _ = self._jenkins('GET', base, self._job_path(job) + '/api/json?tree=fullName,buildable,property[parameterDefinitions[name,type,choices,required,minValue,maxValue,defaultParameterValue[value]]]', authorization)
        if value.get('fullName') != job:
            raise ServiceWorkflowError('Jenkins did not confirm the requested job identity.')
        params = []
        for prop in value.get('property', [])[:30]:
            if not isinstance(prop, dict):
                continue
            for item in prop.get('parameterDefinitions', [])[:50]:
                if not isinstance(item, dict):
                    continue
                name = _safe(item.get('name'), 64)
                kind = _safe(item.get('type', ''), 100)
                default = item.get('defaultParameterValue')
                default = default if isinstance(default, dict) else {}
                choices = [_bounded_text(choice, 200) for choice in item.get('choices', [])[:50]]
                try:
                    actual_default = parameter_text(str(default.get('value', '')), 1000,
                        multiline=kind.rsplit('.', 1)[-1] == 'TextParameterDefinition')
                except ValueError:
                    raise ServiceWorkflowError('Jenkins returned an invalid typed parameter default.') from None
                # Keep the authoritative values private. Name/value association
                # matters even for weak literals in ordinary String parameters.
                protected = (any(word in kind.lower() for word in ('password', 'credential'))
                    or contains_sensitive_configuration(json.dumps({name: {'default': actual_default, 'choices': choices}}))
                    or any(contains_sensitive_material(value) or contains_sensitive_configuration(value)
                           or value in ('[withheld]', '[protected content withheld]')
                           for value in [actual_default, *choices]))
                params.append({'name': name, 'type': kind, 'choices': choices, 'default': actual_default,
                    '_protected': protected,
                    'has_default': 'value' in default and default['value'] is not None,
                    'required': item.get('required') is True,
                    'min_value': _safe(str(item['minValue']), 100) if item.get('minValue') is not None else None,
                    'max_value': _safe(str(item['maxValue']), 100) if item.get('maxValue') is not None else None})
        if len({item['name'] for item in params}) != len(params):
            raise ServiceWorkflowError('Jenkins returned ambiguous parameter definitions.')
        evidence = {'job': job, 'buildable': value.get('buildable') is True, 'parameters': params}
        return base, authorization, evidence

    def jenkins_job(self, job):
        base, _, evidence = self._jenkins_job(job)
        public = {**evidence, 'parameters': [
            {**{key: value for key, value in item.items() if key != '_protected'},
             **({'default': '[withheld]', 'choices': []} if item['_protected'] else {})}
            for item in evidence['parameters']]}
        return [self._source('jenkins', 'Jenkins pipeline ' + job, public, base + self._job_path(job) + '/')], {
            'availability': {'jenkins': {'state': 'available'}}}

    @staticmethod
    def _parameter_value(definition, value):
        """Canonical values follow current Jenkins definitions, never Python truthiness."""
        kind = definition['type'].rsplit('.', 1)[-1]
        text = value if isinstance(value, str) else str(value)
        try:
            text = parameter_text(text, MAX_BODY_CHARS, multiline=kind == 'TextParameterDefinition')
        except ValueError:
            raise ServiceWorkflowError('A Jenkins parameter does not match its declared text type.') from None
        if definition['choices']:
            if text not in definition['choices']:
                raise ServiceWorkflowError('A Jenkins parameter is outside its declared choices.')
        if kind == 'BooleanParameterDefinition':
            if text.strip().casefold() not in ('true', 'false'):
                raise ServiceWorkflowError('A Boolean Jenkins parameter requires true or false; no build was triggered.')
            return text.strip().casefold()
        if kind in ('StringParameterDefinition', 'TextParameterDefinition'):
            if definition['required'] and not text.strip():
                raise ServiceWorkflowError('A required Jenkins parameter is empty; ask the original requester.')
            return text
        if kind in ('IntegerParameterDefinition', 'LongParameterDefinition', 'NumberParameterDefinition',
                    'DoubleParameterDefinition', 'FloatParameterDefinition'):
            try:
                if len(text) > 1000:
                    raise ValueError
                number = Decimal(text.strip())
                if not number.is_finite() or abs(number.adjusted()) > 1000:
                    raise ValueError
                if kind in ('IntegerParameterDefinition', 'LongParameterDefinition'):
                    bits = 32 if kind == 'IntegerParameterDefinition' else 64
                    if number != number.to_integral_value() or not -(2 ** (bits-1)) <= number < 2 ** (bits-1):
                        raise ValueError
                for field, lower in (('min_value', True), ('max_value', False)):
                    if definition[field] is not None:
                        bound = Decimal(definition[field])
                        if not bound.is_finite() or (number < bound if lower else number > bound):
                            raise ValueError
                if number == 0:
                    return '0'
                if kind == 'FloatParameterDefinition' and abs(number) > Decimal('3.4028235e38'):
                    raise ValueError
                if kind == 'DoubleParameterDefinition' and abs(number) > Decimal('1.7976931348623157e308'):
                    raise ValueError
                normalized = format(number, 'f')
                return normalized.rstrip('0').rstrip('.') if '.' in normalized else normalized
            except (InvalidOperation, ValueError, OverflowError):
                raise ServiceWorkflowError('A numeric Jenkins parameter does not match its declared type or bounds.') from None
        if definition['choices']:
            return text
        raise ServiceWorkflowError('That Jenkins parameter type is not supported by the bounded pipeline adapter.')

    def _effective_parameters(self, definitions, supplied):
        defined = {item['name']: item for item in definitions}
        if set(supplied) - set(defined):
            raise ServiceWorkflowError('The requested Jenkins parameters are not defined by that job.')
        effective = {}
        for name, definition in defined.items():
            if definition['_protected']:
                if name in supplied:
                    raise ServiceWorkflowError('Secret Jenkins parameters must remain in the configured pipeline.')
                # Omission preserves Jenkins' actual configured default. A
                # public mask is never an operational parameter value.
                continue
            if name in supplied or definition['has_default']:
                if supplied.get(name) in ('[withheld]', '[protected content withheld]'):
                    raise ServiceWorkflowError('A display mask cannot be used as a Jenkins parameter value.')
                effective[name] = self._parameter_value(definition, supplied.get(name, definition['default']))
            elif definition['required']:
                raise ServiceWorkflowError('A required Jenkins parameter is missing; ask the original requester.')
        canonical = []
        for definition in sorted(definitions, key=lambda item: item['name']):
            item = {key: value for key, value in definition.items() if key != '_protected'}
            if item['has_default'] and not definition['_protected']:
                item['default'] = self._parameter_value({**item, 'required': False}, item['default'])
            canonical.append(item)
        return effective, canonical

    @staticmethod
    def _provenance(build, lines):
        description = build.get('description') or ''
        if not isinstance(description, str) or len(description) > 12000:
            raise ServiceWorkflowError('The build description exceeds its bounded annotation scope.')
        observed = set(html.unescape(re.sub(r'<[^>]{0,2000}>', '\n', description)).splitlines())
        for action in build.get('actions', [])[:64]:
            if isinstance(action, dict):
                for cause in action.get('causes', [])[:64]:
                    if isinstance(cause, dict):
                        for key in ('note', 'shortDescription'):
                            text = cause.get(key)
                            if isinstance(text, str) and len(text) <= 2000:
                                observed.update(html.unescape(text).splitlines())
        return all(line in observed for line in lines)

    def _owned_requesters(self, base, job, queue_id):
        from .action_state import ActionStateError, jenkins_queued_receipts
        if self.private_dir is None:
            raise ServiceWorkflowError('The private queued-build evidence is required for requester annotation.')
        try:
            receipts = jenkins_queued_receipts(self.private_dir, base, job, queue_id)
        except ActionStateError as error:
            raise ServiceWorkflowError(str(error), state='blocked') from None
        return sorted({json.loads(source.text)['attribution'] for source in receipts})

    def _build(self, base, authorization, job, number):
        path = self._job_path(job) + '/' + str(number) + '/'
        value, _ = self._jenkins('GET', base, path + 'api/json?tree=number,url,building,result,duration,description,actions[causes[shortDescription,note]]', authorization)
        if (type(value.get('number')) is not int or value['number'] != number or value.get('url') != base + path
                or type(value.get('building')) is not bool):
            raise ServiceWorkflowError('Jenkins did not confirm the exact requested build identity.')
        return value, path

    def annotate_jenkins_build(self, job, queue_id, *, session):
        from .action_state import ActionSession, ActionStateError, jenkins_resolution
        if (not isinstance(session, ActionSession) or not session.active or self.private_dir is None
                or session.private_dir.resolve() != self.private_dir.resolve() or not callable(self.admission)):
            raise ServiceWorkflowError('Current action admission is required for requester metadata writes.')
        self._job(job, write=True)
        if type(queue_id) is not int or not 0 < queue_id < 10**15:
            raise ServiceWorkflowError('Give the exact owned Jenkins queue identity.')
        base, authorization = self._jenkins_connection()
        lines = self._owned_requesters(base, job, queue_id)
        if not lines:
            raise ServiceWorkflowError('Only a build this assistant queued can receive requester metadata.')
        # This fixed GET also records the immutable queue/build binding when the
        # queue has started. It performs no metadata write or account renewal.
        self.jenkins_status(job, queue_id=queue_id)
        try:
            number = jenkins_resolution(self.private_dir, base, job, queue_id)
        except ActionStateError as error:
            raise ServiceWorkflowError(str(error), state='blocked') from None
        if number is None:
            return self._source('jenkins', 'Jenkins requester annotation pending: ' + job,
                {'job': job, 'queue_id': queue_id, 'requester_provenance': 'pending', 'status': 'queued'},
                base + '/queue/item/' + str(queue_id) + '/')
        build, path = self._build(base, authorization, job, number)
        if self._provenance(build, lines):
            return self._source('jenkins', 'Jenkins requester provenance verified: ' + job,
                {'job': job, 'queue_id': queue_id, 'build_number': number, 'requester_provenance': 'verified'}, base + path)
        before = build.get('description') or ''
        missing = [line for line in lines if not self._provenance(build, [line])]
        after = before + ('\n' if before else '') + '\n'.join(html.escape(line) for line in missing)
        if len(after) > 12000:
            raise ServiceWorkflowError('The build description has no bounded room for requester metadata.')
        from .action_state import private_identity_key
        try:
            key = private_identity_key(self.private_dir)
            if key is None:
                raise ActionStateError('Private metadata identity is unavailable.')
        except ActionStateError:
            raise ServiceWorkflowError('The private Jenkins metadata identity is unavailable; reconcile before writing.', state='blocked') from None
        scope = base + path
        before_sha = definition_fingerprint({'description': before}, key, scope=scope)
        after_sha = definition_fingerprint({'description': after}, key, scope=scope)
        target = definition_fingerprint({'queue_id': queue_id, 'build_number': number,
                                         'before': before_sha, 'after': after_sha}, key, scope=scope)
        self.admission()
        ordinal = session.begin('jenkins_annotation', {'target': target})
        invoked, awaiting_readback = False, False
        try:
            self.admission()
            invoked = True
            _, headers = self._jenkins('POST', base, path + 'submitDescription', authorization, {'description': after})
            awaiting_readback = True
            readback, _ = self._build(base, authorization, job, number)
            if readback.get('description') != after or not self._provenance(readback, lines):
                raise ServiceWorkflowError('The requester metadata write did not pass exact readback; do not repeat the build.', uncertain=True)
            value = {'kind': 'jenkins_annotation', 'job': job, 'queue_id': queue_id, 'build_number': number,
                'url': base + path, 'verified': 'remote_requester_provenance', 'requester_count': len(lines),
                'attribution_sha256': hashlib.sha256('\n'.join(lines).encode()).hexdigest(),
                'before_sha256': before_sha, 'after_sha256': after_sha,
                'cleanup_confirmed': headers.get('x-owned-cleanup-confirmed') != 'false', 'identity_version': 'opaque_hmac_v1'}
            identity = 'action-jenkins-annotation-' + definition_fingerprint({'request': session.request, 'target': target}, key, scope=scope)[:24]
            source = Source(identity, 'Jenkins requester metadata verified: ' + job, json.dumps(value, sort_keys=True), base + path, 'action')
            session.complete(ordinal, source)
            return source
        except ServiceWorkflowError as error:
            if awaiting_readback:
                error.uncertain = True
            session.hold(ordinal, cleanup_confirmed=not error.uncertain,
                reason='jenkins_annotation: requester metadata did not complete with verified readback')
            raise
        except Exception:
            session.hold(ordinal, not_started=not invoked,
                reason='jenkins_annotation: metadata outcome is unknown; never retrigger the build' if invoked else
                       'jenkins_annotation: requester admission changed before invocation')
            raise ServiceWorkflowError('Requester metadata is unconfirmed; the original build will not be triggered again.', uncertain=invoked) from None

    def start_jenkins_build(self, job, params, *, session, attribution):
        from .action_state import ActionSession, ActionStateError, private_identity_key
        from .native_audit import delivery_caps
        if not isinstance(session, ActionSession) or not session.active or self.private_dir is None or session.private_dir.resolve() != self.private_dir.resolve():
            raise ServiceWorkflowError('An active authorized action session is required for a Jenkins build.')
        request = self._job(job, params, write=True)
        base, authorization, metadata = self._jenkins_job(job)
        attribution = _safe(attribution, 400)
        effective, canonical = self._effective_parameters(metadata['parameters'], request['params'])
        receipts = session.receipts
        if any(receipt.id.startswith('action-jenkins-build-')
               and json.loads(receipt.text).get('identity_version') != 'opaque_hmac_v1' for receipt in receipts):
            raise ServiceWorkflowError('An earlier Jenkins receipt requires private reconciliation; do not trigger it again.', state='blocked')
        if not callable(self.admission):
            raise ServiceWorkflowError('Current requester admission is required before a Jenkins build.')
        try:
            key = private_identity_key(self.private_dir)
            if key is None:
                if not metadata['buildable'] or sum(source.id.startswith('action-jenkins-build-') for source in receipts) >= delivery_caps(self.preferences)['jenkins_build']:
                    raise ServiceWorkflowError('That Jenkins pipeline is not currently admitted or buildable.')
                self.admission()
                session._execution_barrier()
                key = private_identity_key(self.private_dir, create=True)
        except ActionStateError:
            raise ServiceWorkflowError('The private Jenkins comparison identity is unavailable; reconcile before another build.', state='blocked') from None
        scope = base + self._job_path(job)
        definitions_sha256 = definition_fingerprint(canonical, key, scope=scope)
        parameters_sha256 = definition_fingerprint({'parameters': effective}, key, scope=scope)
        target = definition_fingerprint({'parameters': effective, 'definitions': definitions_sha256}, key, scope=scope)
        identity = 'action-jenkins-build-' + definition_fingerprint({'request': session.request, 'target': target}, key, scope=scope)[:24]
        for receipt in receipts:
            if receipt.id.startswith('action-jenkins-build-'):
                previous = json.loads(receipt.text)
                if previous['job'] == job:
                    if previous.get('definitions_sha256') != definitions_sha256:
                        raise ServiceWorkflowError('Jenkins parameter definitions changed after an earlier build; reconcile its queue or build instead of triggering again.', state='blocked')
                    if previous.get('parameters_sha256') == parameters_sha256:
                        return receipt
        previous = sum(source.id.startswith('action-jenkins-build-') for source in receipts)
        if previous >= delivery_caps(self.preferences)['jenkins_build']:
            raise ServiceWorkflowError('The per-request Jenkins build limit was reached.')
        if not callable(self.admission):
            raise ServiceWorkflowError('Current requester admission is required before a Jenkins build.')
        if not metadata['buildable']:
            raise ServiceWorkflowError('That Jenkins pipeline is not currently buildable.')
        self.admission()
        ordinal = session.begin('jenkins', {'target': target})
        invoked = False
        try:
            self.admission()
            invoked = True
            # Cause is parent metadata, separate from the model's job values.
            # Ordinary Jenkins account auth may ignore it; annotation readback
            # is still required before claiming remote requester provenance.
            declared_names = {definition['name'] for definition in metadata['parameters']}
            form = {**effective, **({'cause': attribution} if 'cause' not in declared_names else {})}
            _, headers = self._jenkins('POST', base, self._job_path(job) + ('/buildWithParameters' if metadata['parameters'] else '/build'), authorization, form)
            location = urllib.parse.urljoin(base + '/', str(headers.get('location', '')))
            match = re.fullmatch(re.escape(base) + r'/queue/item/([1-9][0-9]{0,14})/?', location)
            if match is None:
                raise ServiceWorkflowError('Jenkins accepted the request without a verified queue identity; it will not be triggered again.', uncertain=True)
            queue_id = int(match[1])
            value = {'kind': 'jenkins_build', 'job': job, 'queue_id': queue_id, 'status': 'queued',
                     'verified': 'queue_accepted', 'url': base + '/queue/item/' + str(queue_id) + '/',
                     'attribution': attribution, 'target': target,
                     'cleanup_confirmed': headers.get('x-owned-cleanup-confirmed') != 'false',
                     'definitions_sha256': definitions_sha256, 'parameters_sha256': parameters_sha256,
                     'requester_provenance': 'pending', 'identity_version': 'opaque_hmac_v1'}
            source = Source(identity, 'Jenkins build queued: ' + job, json.dumps(value, sort_keys=True), value['url'], 'action')
            session.complete(ordinal, source)
            return source
        except ServiceWorkflowError as error:
            session.hold(ordinal, cleanup_confirmed=not error.uncertain, reason='jenkins_build: pipeline request did not complete with a verified queue receipt')
            raise
        except Exception:
            session.hold(ordinal, not_started=not invoked,
                         reason='jenkins_build: pipeline outcome is unknown; do not retrigger' if invoked else
                                'jenkins_build: requester admission changed before invocation')
            raise ServiceWorkflowError('The Jenkins outcome is unknown; retain the hold and do not trigger it again.', uncertain=True) from None

    def jenkins_status(self, job, queue_id=None, build_number=None, *, _queue_context=None):
        self._job(job)
        if (queue_id is None) == (build_number is None) or any(type(value) is not int or not 0 < value < 10**15 for value in (queue_id, build_number) if value is not None):
            raise ServiceWorkflowError('Give exactly one valid Jenkins queue ID or build number.')
        base, authorization = self._jenkins_connection()
        if queue_id is not None:
            if self.private_dir is not None:
                from .action_state import ActionStateError, jenkins_resolution
                try:
                    resolved = jenkins_resolution(self.private_dir, base, job, queue_id)
                except ActionStateError as error:
                    raise ServiceWorkflowError(str(error), state='blocked') from None
                if resolved is not None:
                    return self.jenkins_status(job, build_number=resolved, _queue_context=queue_id)
            value, _ = self._jenkins('GET', base, '/queue/item/' + str(queue_id) + '/api/json?tree=id,cancelled,task[fullName],executable[number,url]', authorization)
            if value.get('id') != queue_id or not isinstance(value.get('task'), dict) or value['task'].get('fullName') != job:
                raise ServiceWorkflowError('The Jenkins queue item belongs to another job or has no verified identity.')
            executable = value.get('executable')
            if isinstance(executable, dict):
                number = executable.get('number')
                expected = base + self._job_path(job) + '/' + str(number) + '/'
                if type(number) is not int or number < 1 or executable.get('url') != expected:
                    raise ServiceWorkflowError('Jenkins returned an unverified queued build identity.')
                if self.private_dir is not None:
                    from .action_state import ActionStateError, record_jenkins_resolution
                    try:
                        record_jenkins_resolution(self.private_dir, base, job, queue_id, number)
                    except ActionStateError as error:
                        raise ServiceWorkflowError(str(error), state='blocked') from None
                return self.jenkins_status(job, build_number=number, _queue_context=queue_id)
            evidence = {'job': job, 'queue_id': queue_id, 'status': 'cancelled' if value.get('cancelled') is True else 'queued'}
            url = base + '/queue/item/' + str(queue_id) + '/'
        else:
            value, path = self._build(base, authorization, job, build_number)
            result = value.get('result')
            if not value['building'] and result not in ('SUCCESS', 'FAILURE', 'ABORTED', 'UNSTABLE', 'NOT_BUILT'):
                raise ServiceWorkflowError('Jenkins has not reported a verified terminal build result.')
            evidence = {'job': job, 'build_number': build_number, 'status': 'running' if value['building'] else result,
                        'successful': not value['building'] and result == 'SUCCESS'}
            if _queue_context is not None and self.private_dir is not None:
                lines = self._owned_requesters(base, job, _queue_context)
                evidence['requester_provenance'] = ('verified' if self._provenance(value, lines) else 'pending') if lines else 'not_recorded_by_assistant'
            url = base + path
        return [self._source('jenkins', 'Jenkins build status: ' + job, evidence, url)], {'availability': {'jenkins': {'state': 'available'}}}
