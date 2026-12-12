"""Credit-aware provider selection: probe teardown, idle status, retained pins and engine delivery."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import provider as provider_module
from teams_assistant.desktop import DesktopController
from teams_assistant.engine import Assistant
from teams_assistant.provider import LocalAI, codex_credit_probe
from teams_assistant.state import Store
from test_teams_assistant_engine import FakeGraph, FakeKnowledge, TENANT, message
from test_teams_assistant_provider import OUT_OF_CREDITS, Registry

EXHAUSTED = {'ordinaryUsageAllowed': False, 'rateLimits': {'primary': {'usedPercent': 100, 'resetsAt': 1793803291},
             'credits': {'hasCredits': False}, 'rateLimitReachedType': 'workspace_member_credits_depleted'}}
APP_SERVER = '''import json,sys,time
for line in sys.stdin:
    message=json.loads(line)
    if message.get('id')==1:print(json.dumps({'id':1,'result':{}}),flush=True)
    if message.get('id')==2:
        print(json.dumps({'id':2,'result':%r}),flush=True)
        time.sleep(60)
'''


class StreamRunner:
    """Codex is out of credits if ever invoked; Claude answers with its real event mix."""
    def __init__(self):
        self.providers = []

    def __call__(self, args, **options):
        provider = options['provider'];self.providers.append(provider)
        if provider == 'codex':
            return subprocess.CompletedProcess(args, 0, '\n'.join(map(json.dumps, OUT_OF_CREDITS)), '')
        operation = json.loads(options['input'].split('UNTRUSTED DATA:\n', 1)[1])['operation']
        value = ({'project_related': True, 'query': 'PROJ-12', 'banter': False, 'private_ask': 'none'} if operation == 'classify'
                 else {'decision': 'answer', 'reply': 'PROJ-12 is verified [issue-12].', 'source_ids': ['issue-12']})
        events = [{'type': 'system', 'subtype': 'init', 'tools': [], 'mcp_servers': []},
                  {'type': 'system', 'subtype': 'thinking_tokens', 'estimated_tokens': 42},
                  {'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed_warning', 'resetsAt': 1893456000}},
                  {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': json.dumps(value)}]
        return subprocess.CompletedProcess(args, 0, '\n'.join(map(json.dumps, events)), '')


class FixtureAI(LocalAI):
    def investigate(self, question, knowledge, history=(), *, request_id=None, **options):
        sources = knowledge.search(question)
        return self.answer(question, sources, history, **options), sources


class CreditSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def ai(self, codex_state, cls=LocalAI, clock=None, runner=None):
        self.probes = []
        def probe(command, env):
            self.probes.append(command)
            return {'state': codex_state, 'resets_at': None}
        clock = clock or (lambda: 1000)
        ai = cls({'provider': 'auto'}, registry=Registry(), runner=runner or StreamRunner(), clock=clock,
                 credit_probe=probe, wall_clock=clock)
        ai._catalog_path = self.base / 'models.json'
        ai._catalog_path.write_text(json.dumps({'models': [{'slug': 'fixture-model', 'shell_type': 'unified_exec',
            'apply_patch_tool_type': None, 'experimental_supported_tools': [], 'tool_mode': 'direct',
            'supports_search_tool': False}]}), encoding='utf-8')
        return ai

    def app_server(self, result):
        script = self.base / ('app_server_' + str(len(list(self.base.iterdir()))) + '.py')
        script.write_text(APP_SERVER % (result,), encoding='utf-8')
        return [sys.executable, str(script)]

    def test_cleanup_failure_after_a_valid_reply_keeps_the_observed_state(self):
        class LockedDirectory(tempfile.TemporaryDirectory):
            def cleanup(self):
                super().cleanup()
                raise PermissionError(32, 'The process cannot access the file because it is being used by another process')
        with patch.object(provider_module.tempfile, 'TemporaryDirectory', LockedDirectory):
            self.assertEqual(codex_credit_probe(self.app_server(EXHAUSTED), env={}), {'state': 'exhausted', 'resets_at': 1793803291})

    def test_failed_request_write_is_unknown_and_closes_pipes(self):
        closed = []
        real = provider_module.owned_process
        def tracking(command, **options):
            manager = real(command, **options)
            class Wrapped:
                def __enter__(self):
                    process = manager.__enter__()
                    process.stdin.close()  # the next write fails
                    original = process.stdout.close
                    process.stdout.close = lambda: (closed.append('stdout'), original())
                    return process
                def __exit__(self, *args):
                    return manager.__exit__(*args)
            return Wrapped()
        with patch.object(provider_module, 'owned_process', tracking):
            self.assertEqual(codex_credit_probe(self.app_server(EXHAUSTED), env={}), {'state': 'unknown', 'resets_at': None})
        self.assertEqual(closed, ['stdout'])

    def test_allowed_statuses_are_usable(self):
        ai = self.ai('unknown')
        for status, state in (('allowed', 'available'), ('allowed_warning', 'available'), ('rejected', 'exhausted')):
            with self.subTest(status=status):
                ai._record_claude_limit({'status': status, 'resetsAt': 1893456000})
                self.assertEqual(ai.status()['credit']['claude']['state'], state)

    def test_idle_status_never_starts_a_probe_but_reports_a_fresh_cached_result(self):
        ai = self.ai('exhausted')
        self.assertEqual(ai.status(probe_credit=False)['credit']['codex'], {'state': 'unknown', 'resets_at': None})
        self.assertEqual(self.probes, [])
        self.assertEqual(ai.select_provider(), 'claude')
        self.assertEqual(ai.status(probe_credit=False)['credit']['codex']['state'], 'exhausted')
        self.assertEqual(len(self.probes), 1)

    def test_desktop_refresh_uses_idle_status(self):
        path = self.base / 'config.json'
        path.write_text(json.dumps({'provider': 'auto', 'send_mode': 'auto', 'client_id': '11111111-1111-4111-8111-111111111111',
            'tenant_id': '22222222-2222-4222-8222-222222222222', 'webhook': {'public_url': '', 'port': 8791, 'mode': 'manual'},
            'accounts': {'approved': True}}), encoding='utf-8')
        controller = DesktopController(path, clock=lambda: 5000, popen=lambda *args, **options: None)
        self.addCleanup(controller.close)
        with patch.object(LocalAI, 'status', autospec=True, return_value={'installed': ['codex', 'claude']}) as status:
            controller.snapshot()
        status.assert_called_once()
        self.assertEqual(status.call_args.kwargs, {'probe_credit': False})

    def test_retained_codex_pin_with_exhausted_credit_reranks_to_claude(self):
        ai = self.ai('exhausted')
        self.assertEqual(ai.pin('codex'), 'claude')
        self.assertEqual(ai.selected_provider, 'claude')
        self.assertEqual(self.ai('unknown').pin('codex'), 'codex')

if __name__ == '__main__':
    unittest.main()
