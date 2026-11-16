"""Delivery broker with real git (temp owner repo, local bare remotes, --shared agent clones) and fake HTTP; no network."""
import base64
from email.message import Message
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.native_delivery import DeliveryBroker, DeliveryError, read_delivery_credentials

JIRA_SITE = example_organization.PROFILE.atlassian_site
from teams_assistant.native_guard import GuardRefusal


CREDENTIALS = {'email': 'delivery-bot@example.test', 'jira_token': 'jira-token-fixture-7Q2', 'bitbucket_token': 'bb-token-fixture-9Z4'}  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
ATTRIBUTION = 'Requested by Ana Reyes via Teams (https://teams.microsoft.com/l/message/19:abc/1700000000000)'
GIT = shutil.which('git')
SH = shutil.which('sh')


class Recorder:
    """subprocess.run wrapper that keeps every command and environment the broker used."""
    def __init__(self):
        self.calls = []

    def __call__(self, command, **options):
        self.calls.append((list(command), dict(options.get('env') or {})))
        return subprocess.run(command, **options)


class RepositoryFixture(unittest.TestCase):
    def setUp(self):
        if GIT is None:
            self.skipTest('git is not installed; the broker real-git tests need it')
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        identity = self.base / 'test-gitconfig'
        identity.write_text('[user]\n\tname = Fixture\n\temail = fixture@example.test\n[init]\n\tdefaultBranch = main\n', encoding='utf-8')  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
        self.env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
        self.env.update({'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': str(identity), 'GIT_TERMINAL_PROMPT': '0'})
        self.remote = self.base / 'remote.git'
        self.remote_url = self.remote.as_uri()
        self.git(self.base, 'init', '--bare', '--quiet', str(self.remote))
        seed = self.base / 'seed'
        self.git(self.base, 'init', '--quiet', str(seed))
        (seed / 'a.txt').write_text(''.join(f'line {index} of the original document\n' for index in range(60)), encoding='utf-8')
        (seed / 'b.txt').write_text('keep me\n', encoding='utf-8')
        self.git(seed, 'add', '.')
        self.git(seed, 'commit', '--quiet', '-m', 'seed')
        self.git(seed, 'push', '--quiet', self.remote_url, 'main:main')
        self.owner = self.base / 'owner'
        self.git(self.base, 'clone', '--quiet', self.remote_url, str(self.owner))
        self.clone = self.base / 'scratch' / 'owner'
        self.git(self.base, 'clone', '--quiet', '--shared', str(self.owner), str(self.clone))
        self.git(self.clone, 'checkout', '--quiet', '-b', 'feature/x')
        self.recorder = Recorder()

    def git(self, cwd, *args):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, env=self.env).stdout.decode().strip()

    def commit(self, message='change', **files):
        for name, content in files.items():
            path = self.clone / name.replace('__', '/')
            if content is None:
                self.git(self.clone, 'rm', '--quiet', name)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding='utf-8')
                self.git(self.clone, 'add', name)
        self.git(self.clone, 'commit', '--quiet', '-m', message)
        return self.git(self.clone, 'rev-parse', 'HEAD')

    def remote_head(self, branch):
        result = subprocess.run(['git', '--git-dir=' + str(self.remote), 'rev-parse', '--verify', '--quiet', 'refs/heads/' + branch],
                                capture_output=True, env=self.env)
        return result.stdout.decode().strip() or None

    def broker(self, preferences=None, **options):
        options.setdefault('credentials', lambda: dict(CREDENTIALS))
        options.setdefault('runner', self.recorder)
        options.setdefault('remote_resolver', lambda repository: self.remote_url)
        return DeliveryBroker(self.base / 'private', preferences or {}, **options)

    def request(self, branch='feature/x', **changes):
        return {'kind': 'git_push', 'repository': 'demo-repo', 'branch': branch, 'base': 'main', **changes}


class PushTests(RepositoryFixture):
    def test_feature_push_succeeds_with_receipt_and_no_secret_in_argv_or_files(self):
        sha = self.commit(**{'a.txt': (self.clone / 'a.txt').read_text(encoding='utf-8') + 'one more line\n', 'c.txt': 'new file\n'})
        receipt = self.broker(clock=lambda: 1_800_000_000).push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertEqual(self.remote_head('feature/x'), sha)
        self.assertEqual({key: receipt[key] for key in ('kind', 'target', 'sha', 'attribution', 'at')},
                         {'kind': 'git_push', 'target': 'demo-repo:feature/x', 'sha': sha, 'attribution': ATTRIBUTION,
                          'at': '2027-01-15T08:00:00Z'})
        self.assertRegex(receipt['id'], r'^git-push-[0-9a-f]{24}$')
        self.assertNotIn(CREDENTIALS['bitbucket_token'], json.dumps(receipt))
        for command, env in self.recorder.calls:
            self.assertFalse(any(CREDENTIALS['bitbucket_token'] in part for part in command))
            touching = [part for part in command if str(self.clone) in part]
            self.assertIn(touching, ([], [str(self.clone / '.git')]))
            self.assertTrue(not touching or 'fetch' in command)
            self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')
            self.assertTrue(env['GIT_CONFIG_GLOBAL'].endswith('gitconfig'))
            self.assertIn('core.fsmonitor=false', command)
            self.assertIn('transfer.fsckObjects=true', command)
            self.assertFalse(any(key.startswith('GIT_') and key not in (
                'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_GLOBAL', 'GIT_TERMINAL_PROMPT', 'GIT_NO_LAZY_FETCH', 'GIT_NO_REPLACE_OBJECTS',
                'GIT_OPTIONAL_LOCKS', 'GIT_ASKPASS') for key in env))
        network = [env for command, env in self.recorder.calls if 'push' in command or 'ls-remote' in command]
        self.assertTrue(network)
        self.assertTrue(all(env['NATIVE_BROKER_GIT_TOKEN'] == CREDENTIALS['bitbucket_token'] for env in network))
        self.assertFalse(any('-C' in command and str(self.clone) in command for command, _ in self.recorder.calls))
        for path in (self.base / 'private').rglob('*'):
            if path.is_file():
                self.assertNotIn(CREDENTIALS['bitbucket_token'].encode(), path.read_bytes())
        self.assertEqual(self.git(self.remote, 'for-each-ref', '--format=%(refname)'), 'refs/heads/feature/x\nrefs/heads/main')
        repeated = self.broker().push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertEqual(repeated['sha'], sha)

    def test_push_into_protected_branches_is_refused_before_git_runs(self):
        self.commit(**{'c.txt': 'new\n'})
        for branch in ('main', 'master', 'Main', 'MASTER', 'refs/heads/main'):
            with self.subTest(branch=branch), self.assertRaises(GuardRefusal):
                self.broker().push(self.request(branch), clone_path=self.clone, attribution=ATTRIBUTION)
        with self.assertRaises(GuardRefusal):
            self.broker({'native_protected_branches': ['release/*']}).push(self.request('release/1.0'), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertEqual(self.recorder.calls, [])
        self.assertIsNone(self.remote_head('master'))

    def test_force_delete_and_raw_refspec_forms_are_refused(self):
        self.commit(**{'c.txt': 'new\n'})
        for request in (self.request('+feature/x'), self.request(':feature/x'), self.request('feature/x:main'),
                        self.request(force=True), self.request(refspec='+feature/x:feature/x'), self.request('feature/*')):
            with self.subTest(request=request), self.assertRaises(GuardRefusal):
                self.broker().push(request, clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertEqual(self.recorder.calls, [])

    def test_non_fast_forward_is_rejected_by_the_remote_never_forced(self):
        seed = self.base / 'seed'
        self.git(seed, 'checkout', '--quiet', '-b', 'feature/x')
        (seed / 'other.txt').write_text('someone else\n', encoding='utf-8')
        self.git(seed, 'add', '.')
        self.git(seed, 'commit', '--quiet', '-m', 'other')
        self.git(seed, 'push', '--quiet', self.remote_url, 'feature/x:feature/x')
        existing = self.remote_head('feature/x')
        self.commit(**{'c.txt': 'mine\n'})
        with self.assertRaises(DeliveryError):
            self.broker().push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertEqual(self.remote_head('feature/x'), existing)

    def test_deleting_emptying_or_truncating_commits_are_held(self):
        original = (self.clone / 'a.txt').read_text(encoding='utf-8')
        for name, files in (('deleted', {'b.txt': None}), ('emptied', {'a.txt': ''}), ('truncated', {'a.txt': original[:40]})):
            with self.subTest(name):
                self.git(self.clone, 'reset', '--quiet', '--hard', 'origin/main')
                self.commit(name, **files)
                with self.assertRaisesRegex(GuardRefusal, 'Push held'):
                    self.broker().push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
                self.assertIsNone(self.remote_head('feature/x'))

    def test_secret_in_added_lines_is_refused(self):
        self.commit(**{'settings.py': 'DEBUG = False\nAPI_KEY = "' + 'sk-' + 'live-4f9a8b7c6d5e4f3a2b1c0d9e"\n'})
        with self.assertRaisesRegex(GuardRefusal, 'credential or secret'):
            self.broker().push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertIsNone(self.remote_head('feature/x'))

    def test_malicious_agent_clone_runs_nothing_and_cannot_redirect_the_push(self):
        marker = self.base / 'sentinel-ran'
        sentinel = self.base / 'sentinel.sh'
        sentinel.write_text('#!/bin/sh\necho ran >> ' + marker.as_posix() + '\nexit 0\n', encoding='utf-8', newline='\n')
        sentinel.chmod(0o755)
        evil = self.base / 'evil.git'
        self.git(self.base, 'init', '--bare', '--quiet', str(evil))
        sha = self.commit(**{'.gitattributes': '* filter=evil diff=evil\n', 'c.txt': 'new\n'})
        command = sentinel.as_posix()
        for key, value in (('core.fsmonitor', command), ('filter.evil.clean', command), ('filter.evil.smudge', command),
                           ('filter.evil.process', command), ('filter.evil.required', 'true'), ('diff.evil.textconv', command),
                           ('diff.evil.command', command), ('diff.external', command), ('core.alternateRefsCommand', command),
                           ('uploadpack.packObjectsHook', command), ('core.sshCommand', command), ('core.pager', command),
                           ('url.' + evil.as_uri() + '.insteadOf', self.remote_url), ('url.' + evil.as_uri() + '.pushInsteadOf', self.remote_url),
                           ('remote.origin.pushurl', evil.as_uri()), ('remote.origin.uploadpack', command)):
            self.git(self.clone, 'config', key, value)
        for hook in ('post-checkout', 'pre-push', 'reference-transaction', 'post-merge', 'pre-commit', 'post-index-change'):
            shutil.copy(sentinel, self.clone / '.git' / 'hooks' / hook)
            (self.clone / '.git' / 'hooks' / hook).chmod(0o755)
        receipt = self.broker().push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertEqual(receipt['sha'], sha)
        self.assertFalse(marker.exists(), 'an agent-controlled command ran inside the broker')
        self.assertEqual(self.remote_head('feature/x'), sha)
        self.assertEqual(self.git(evil, 'for-each-ref'), '')

    def test_quarantine_pre_push_hook_rechecks_protected_and_deleting_updates(self):
        sha = self.commit(**{'c.txt': 'new\n'})
        broker = self.broker({'native_protected_branches': ['release/*']})
        broker.push(self.request(), clone_path=self.clone, attribution=ATTRIBUTION)
        quarantine = self.base / 'private' / 'delivery' / 'quarantine' / 'demo-repo.git'
        main = self.remote_head('main')
        for refspec in (sha + ':refs/heads/main', sha + ':refs/heads/MASTER', sha + ':refs/heads/release/2', ':refs/heads/feature/x'):
            with self.subTest(refspec=refspec), self.assertRaises(DeliveryError):
                broker._git('push', '--porcelain', self.remote_url, refspec, git_dir=quarantine, url=self.remote_url, credentials=CREDENTIALS)
        self.assertEqual(self.remote_head('main'), main)
        self.assertIsNone(self.remote_head('MASTER'))
        self.assertIsNone(self.remote_head('release/2'))
        self.assertEqual(self.remote_head('feature/x'), sha)
        broker._git('push', '--porcelain', self.remote_url, sha + ':refs/heads/feature/y', git_dir=quarantine,
                    url=self.remote_url, credentials=CREDENTIALS)
        self.assertEqual(self.remote_head('feature/y'), sha)

    def test_agent_clone_must_be_a_plain_local_repository(self):
        for path in (Path('relative/clone'), self.base / 'missing'):
            with self.subTest(path=path), self.assertRaises(GuardRefusal):
                self.broker().push(self.request(), clone_path=path, attribution=ATTRIBUTION)

    def test_missing_remote_base_is_refused(self):
        self.commit(**{'c.txt': 'new\n'})
        with self.assertRaises(GuardRefusal):
            self.broker().push(self.request(base='develop'), clone_path=self.clone, attribution=ATTRIBUTION)
        self.assertIsNone(self.remote_head('feature/x'))

    @unittest.skipIf(SH is None, 'the askpass helper is a POSIX sh script; no sh is available')
    def test_askpass_helper_supplies_token_only_from_its_environment(self):
        broker = self.broker()
        broker._prepare()
        result = subprocess.run(['git', '-c', 'credential.helper=', 'credential', 'fill'], input=b'protocol=https\nhost=bitbucket.org\npath=example-org/demo-repo.git\n\n',
                                capture_output=True, env=broker._environment(CREDENTIALS), cwd=str(broker.root), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        values = dict(line.split('=', 1) for line in result.stdout.decode().splitlines() if '=' in line)
        self.assertEqual((values['username'], values['password']), ('x-bitbucket-api-token-auth', CREDENTIALS['bitbucket_token']))
        self.assertNotIn(CREDENTIALS['bitbucket_token'], (broker.root / 'askpass.sh').read_text(encoding='utf-8'))


class OwnerRemoteTests(RepositoryFixture):
    def test_production_resolver_reads_owner_repository_config_not_the_agent_clone(self):
        folder = self.base / 'work'
        for name, url in (('demo-repo', 'git@bitbucket.org:example-org/demo-repo.git'), ('outsider', 'https://bitbucket.org/evilcorp/outsider.git')):  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
            repository = folder / name
            self.git(self.base, 'init', '--quiet', str(repository))
            self.git(repository, 'remote', 'add', 'origin', url)
        self.git(self.clone, 'remote', 'set-url', 'origin', 'https://bitbucket.org/example-org/hijack.git')
        broker = DeliveryBroker(self.base / 'private', {'work_folders': [str(folder), str(self.base / 'scratch')]},
                                credentials=lambda: dict(CREDENTIALS), runner=self.recorder)
        broker._prepare()
        self.assertEqual(broker._remote('demo-repo'), 'https://bitbucket.org/example-org/demo-repo.git')
        for repository in ('outsider', 'hijack', 'unknown'):
            with self.subTest(repository=repository), self.assertRaises(GuardRefusal):
                broker._remote(repository)
        with self.assertRaises(GuardRefusal):
            broker.push({**self.request(), 'repository': 'evilcorp/demo-repo'}, clone_path=self.clone, attribution=ATTRIBUTION)

    def test_injected_resolver_cannot_supply_credentials_or_foreign_hosts(self):
        for url in ('https://user:pw@bitbucket.org/example-org/demo.git', 'https://evil.example/example-org/demo.git', 'ssh://git@bitbucket.org/example-org/demo.git'):  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
            with self.subTest(url=url), self.assertRaises(GuardRefusal):
                self.broker(remote_resolver=lambda repository, url=url: url)._remote('demo')


class FakeRunner:
    def __init__(self, stdout=b'', returncode=0):
        self.stdout, self.returncode, self.calls = stdout, returncode, []

    def __call__(self, command, **options):
        self.calls.append((list(command), dict(options.get('env') or {})))
        return subprocess.CompletedProcess(command, self.returncode, self.stdout, b'')


class ProtectedRefTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.private = Path(self.temporary.name) / 'private'

    def test_protected_refs_reads_only_protected_heads_over_askpass(self):
        heads = ('1' * 40 + '\trefs/heads/main\n' + '2' * 40 + '\trefs/heads/feature/master\n'
                 + '3' * 40 + '\trefs/heads/release/1.0\n' + '4' * 40 + '\trefs/heads/master\n').encode()
        runner = FakeRunner(heads)
        broker = DeliveryBroker(self.private, {'native_protected_branches': ['release/*']}, credentials=lambda: dict(CREDENTIALS),
                                runner=runner, remote_resolver=lambda repository: 'https://bitbucket.org/example-org/' + repository + '.git')
        self.assertEqual(broker.protected_refs(['web-api']), {'web-api': {'main': '1' * 40, 'release/1.0': '3' * 40, 'master': '4' * 40}})
        command, env = runner.calls[0]
        self.assertIn('ls-remote', command)
        self.assertIn('https://bitbucket.org/example-org/web-api.git', command)
        self.assertFalse(any(CREDENTIALS['bitbucket_token'] in part for part in command))
        self.assertEqual(env['NATIVE_BROKER_GIT_TOKEN'], CREDENTIALS['bitbucket_token'])
        self.assertTrue(env['GIT_ASKPASS'].endswith('askpass.sh'))
        failing = DeliveryBroker(self.private, {}, credentials=lambda: dict(CREDENTIALS), runner=FakeRunner(returncode=128),
                                 remote_resolver=lambda repository: 'https://bitbucket.org/example-org/' + repository + '.git')
        self.assertEqual(failing.protected_refs(['web-api', '../bad']), {'web-api': None, '../bad': None})

    def test_protected_ref_changes_reports_every_difference(self):
        before = {'app-api': {'main': 'a' * 40, 'master': 'b' * 40}, 'db-migrations': {'master': 'c' * 40}, 'gone': {'main': 'd' * 40}}
        after = {'app-api': {'main': 'e' * 40, 'release/1': 'f' * 40}, 'db-migrations': {'master': 'c' * 40}, 'gone': None}
        self.assertEqual(DeliveryBroker.protected_ref_changes(before, after), [
            {'repository': 'app-api', 'branch': 'main', 'before': 'a' * 40, 'after': 'e' * 40, 'change': 'moved'},
            {'repository': 'app-api', 'branch': 'master', 'before': 'b' * 40, 'after': None, 'change': 'deleted'},
            {'repository': 'app-api', 'branch': 'release/1', 'before': None, 'after': 'f' * 40, 'change': 'created'},
            {'repository': 'gone', 'branch': None, 'before': None, 'after': None, 'change': 'unavailable'}])
        self.assertEqual(DeliveryBroker.protected_ref_changes(before, before), [])


class FakeResponse:
    def __init__(self, status, value, content_type='application/json'):
        self.status = status
        self.headers = Message()
        self.headers['Content-Type'] = content_type
        self.body = io.BytesIO(json.dumps(value).encode())

    def read(self, limit=-1):
        return self.body.read(limit)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeHttp:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request, timeout=None):
        self.requests.append({'method': request.get_method(), 'url': request.full_url, 'headers': dict(request.header_items()),
                              'body': json.loads(request.data) if request.data else None, 'timeout': timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def pull_request(pr_id=7, destination='develop', state='OPEN'):
    return {'id': pr_id, 'state': state, 'destination': {'branch': {'name': destination}}, 'source': {'branch': {'name': 'feature/x'}},
            'links': {'html': {'href': f'https://bitbucket.org/example-org/web-api/pull-requests/{pr_id}'}}}


class RestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.private = Path(self.temporary.name) / 'private'

    def broker(self, http, preferences=None):
        return DeliveryBroker(self.private, preferences or {}, credentials=lambda: dict(CREDENTIALS), http=http, clock=lambda: 0)

    @staticmethod
    def basic(token):
        return 'Basic ' + base64.b64encode((CREDENTIALS['email'] + ':' + token).encode()).decode()

    def test_default_http_is_the_redirect_refusing_opener(self):
        broker = DeliveryBroker(self.private, {}, credentials=lambda: dict(CREDENTIALS))
        self.assertIsNot(broker.http, urllib.request.urlopen)

    def test_create_pr_appends_attribution_and_returns_receipt(self):
        http = FakeHttp(FakeResponse(201, pull_request(12)))
        receipt = self.broker(http).create_pr({'kind': 'pr_create', 'repository': 'web-api', 'source': 'feature/x',
                                               'destination': 'develop', 'title': 'ENG-1 tidy'}, attribution=ATTRIBUTION)
        sent = http.requests[0]
        self.assertEqual((sent['method'], sent['url']), ('POST', 'https://api.bitbucket.org/2.0/repositories/example-org/web-api/pullrequests'))
        self.assertEqual(sent['headers']['Authorization'], self.basic(CREDENTIALS['bitbucket_token']))
        self.assertEqual(sent['body']['description'], ATTRIBUTION)
        self.assertEqual((sent['body']['source'], sent['body']['destination']), ({'branch': {'name': 'feature/x'}}, {'branch': {'name': 'develop'}}))
        self.assertEqual({key: receipt[key] for key in ('kind', 'target', 'url', 'attribution', 'at', 'pr')},
                         {'kind': 'pr_create', 'target': 'web-api:feature/x->develop', 'url': 'https://bitbucket.org/example-org/web-api/pull-requests/12',
                          'attribution': ATTRIBUTION, 'at': '1970-01-01T00:00:00Z', 'pr': 12})
        self.assertNotIn(CREDENTIALS['bitbucket_token'], json.dumps(receipt))

    def test_create_pr_refusals_and_failures(self):
        request = {'kind': 'pr_create', 'repository': 'web-api', 'source': 'feature/x', 'destination': 'master', 'title': 'x'}
        http = FakeHttp()
        with self.assertRaises(GuardRefusal):
            self.broker(http).create_pr(request, attribution=ATTRIBUTION)
        with self.assertRaises(GuardRefusal):
            self.broker(http).create_pr({**request, 'destination': 'develop', 'title': 'token ghp_' + 'a' * 30}, attribution=ATTRIBUTION)
        self.assertEqual(http.requests, [])
        with self.assertRaises(DeliveryError):
            self.broker(FakeHttp(FakeResponse(201, pull_request(3, 'main')))).create_pr({**request, 'destination': 'develop'}, attribution=ATTRIBUTION)
        error = urllib.error.HTTPError('https://api.bitbucket.org', 400, 'bad', Message(), io.BytesIO(b'{}'))
        with self.assertRaisesRegex(DeliveryError, '^Bitbucket did not create the pull request.$'):
            self.broker(FakeHttp(error)).create_pr({**request, 'destination': 'develop'}, attribution=ATTRIBUTION)

    def test_merge_refused_when_server_destination_is_protected_even_if_request_says_feature(self):
        http = FakeHttp(FakeResponse(200, pull_request(7, 'master')))
        with self.assertRaisesRegex(GuardRefusal, 'protected branch'):
            self.broker(http).merge_pr({'kind': 'pr_merge', 'repository': 'web-api', 'pr_id': 7, 'destination': 'feature/y'}, attribution=ATTRIBUTION)
        self.assertEqual([item['method'] for item in http.requests], ['GET'])
        http = FakeHttp(FakeResponse(200, pull_request(7, 'release/5')))
        with self.assertRaises(GuardRefusal):
            self.broker(http, {'native_protected_branches': ['release/*']}).merge_pr(
                {'kind': 'pr_merge', 'repository': 'web-api', 'pr_id': 7, 'destination': 'develop'}, attribution=ATTRIBUTION)
        self.assertEqual(len(http.requests), 1)

    def test_merge_checks_claimed_destination_and_state(self):
        request = {'kind': 'pr_merge', 'repository': 'web-api', 'pr_id': 7, 'destination': 'develop'}
        for current in (pull_request(7, 'feature/other'), pull_request(7, 'develop', 'MERGED'), pull_request(8, 'develop')):
            http = FakeHttp(FakeResponse(200, current))
            with self.subTest(current=current), self.assertRaises(GuardRefusal):
                self.broker(http).merge_pr(request, attribution=ATTRIBUTION)
            self.assertEqual(len(http.requests), 1)
        with self.assertRaises(GuardRefusal):
            self.broker(FakeHttp()).merge_pr({**request, 'destination': 'main'}, attribution=ATTRIBUTION)

    def test_merge_success_and_queued_receipts(self):
        merged = {**pull_request(7), 'state': 'MERGED', 'merge_commit': {'hash': 'abcdef1234567'}}
        http = FakeHttp(FakeResponse(200, pull_request(7)), FakeResponse(200, merged))
        receipt = self.broker(http).merge_pr({'kind': 'pr_merge', 'repository': 'web-api', 'pr_id': 7, 'destination': 'develop'}, attribution=ATTRIBUTION)
        self.assertEqual([(item['method'], item['url']) for item in http.requests], [
            ('GET', 'https://api.bitbucket.org/2.0/repositories/example-org/web-api/pullrequests/7'),
            ('POST', 'https://api.bitbucket.org/2.0/repositories/example-org/web-api/pullrequests/7/merge')])
        self.assertIn(ATTRIBUTION, http.requests[1]['body']['message'])
        self.assertEqual((receipt['kind'], receipt['sha'], receipt['state'], receipt['target']), ('pr_merge', 'abcdef1234567', 'merged', 'web-api:#7->develop'))
        queued = self.broker(FakeHttp(FakeResponse(200, pull_request(7)), FakeResponse(202, {}))).merge_pr(
            {'kind': 'pr_merge', 'repository': 'web-api', 'pr_id': 7, 'destination': 'develop'}, attribution=ATTRIBUTION)
        self.assertEqual((queued['state'], queued['url']), ('merge_queued', 'https://bitbucket.org/example-org/web-api/pull-requests/7'))
        self.assertNotIn('sha', queued)
        with self.assertRaises(DeliveryError):
            self.broker(FakeHttp(FakeResponse(200, pull_request(7)), FakeResponse(200, pull_request(7)))).merge_pr(
                {'kind': 'pr_merge', 'repository': 'web-api', 'pr_id': 7, 'destination': 'develop'}, attribution=ATTRIBUTION)

    def test_jira_comment_is_adf_with_attribution_first(self):
        http = FakeHttp(FakeResponse(201, {'id': '10042', 'self': JIRA_SITE + '/rest/api/3/issue/1/comment/10042'}))
        receipt = self.broker(http, {'native_jira_projects': ['ENG']}).jira_comment(
            {'kind': 'jira_comment', 'issue_key': 'eng-123', 'body': 'Deployed to stage1.\nAll checks green.\n\nNext: QA.'}, attribution=ATTRIBUTION)
        sent = http.requests[0]
        self.assertEqual((sent['method'], sent['url']), ('POST', JIRA_SITE + '/rest/api/3/issue/ENG-123/comment'))
        self.assertEqual(sent['headers']['Authorization'], self.basic(CREDENTIALS['jira_token']))
        self.assertEqual(sent['body'], {'body': {'type': 'doc', 'version': 1, 'content': [
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': ATTRIBUTION}]},
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'Deployed to stage1.'}, {'type': 'hardBreak'}, {'type': 'text', 'text': 'All checks green.'}]},
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'Next: QA.'}]}]}})
        self.assertEqual((receipt['kind'], receipt['target'], receipt['url']),
                         ('jira_comment', 'ENG-123', JIRA_SITE + '/browse/ENG-123?focusedCommentId=10042'))

    def test_jira_comment_privacy_and_project_refusals(self):
        http = FakeHttp()
        for request in ({'kind': 'jira_comment', 'issue_key': 'ENG-1', 'body': 'here: password = "hunter2-very-secret"'},
                        {'kind': 'jira_comment', 'issue_key': 'ENG-1', 'body': 'Authorization: Bearer ' + 'x' * 30},
                        {'kind': 'jira_comment', 'issue_key': 'OPS-1', 'body': 'ok'},
                        {'kind': 'pr_merge', 'issue_key': 'ENG-1', 'body': 'ok'}):
            with self.subTest(request=request), self.assertRaises(GuardRefusal):
                self.broker(http, {'native_jira_projects': ['ENG']}).jira_comment(request, attribution=ATTRIBUTION)
        with self.assertRaises(GuardRefusal):
            self.broker(http).jira_comment({'kind': 'jira_comment', 'issue_key': 'ENG-1', 'body': 'ok'}, attribution='token=ghp_' + 'b' * 30)
        self.assertEqual(http.requests, [])
        with self.assertRaises(DeliveryError):
            self.broker(FakeHttp(FakeResponse(200, {'id': 'x'}, 'text/html'))).jira_comment(
                {'kind': 'jira_comment', 'issue_key': 'ENG-1', 'body': 'ok'}, attribution=ATTRIBUTION)


class CredentialTests(unittest.TestCase):
    def test_reads_crlf_file_and_never_echoes_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'work-access.txt'
            path.write_bytes(b'ATLASSIAN_EMAIL=bot@example.test\r\nATLASSIAN_TOKEN=jira-abc\r\nBITBUCKET_ACCESS_TOKEN=bb-def\r\nOTHER=1\r\n')  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
            self.assertEqual(read_delivery_credentials(path), {'email': 'bot@example.test', 'jira_token': 'jira-abc', 'bitbucket_token': 'bb-def'})  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
            path.write_bytes(b'ATLASSIAN_EMAIL=bot@example.test\r\nATLASSIAN_TOKEN=jira-abc\r\n')  # ai-department-allow: email — synthetic fixture address or URL userinfo, not a real identity.
            with self.assertRaises(DeliveryError) as raised:
                read_delivery_credentials(path)
            self.assertNotIn('jira-abc', str(raised.exception))
            with self.assertRaises(DeliveryError):
                read_delivery_credentials(Path(folder) / 'missing.txt')


if __name__ == '__main__':
    unittest.main()
