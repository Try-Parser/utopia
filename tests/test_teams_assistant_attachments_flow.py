"""W3 end to end: attached file text reaches the model inputs only, never storage, logs, evidence or a second sign-in."""
import io
import json
import logging
from pathlib import Path
import sys
import tempfile
from contextlib import redirect_stdout
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import Assistant
from teams_assistant.native_agent import NativeAgent, NativeAgentError
from teams_assistant.provider import LocalAI, ProviderError, ProviderUnavailable, SYSTEM
from teams_assistant.state import Store
from teams_assistant import desktop_files, grounding
from teams_assistant.desktop_supervisor import control
from teams_assistant.logs import LOG_STEMS
from test_teams_assistant_attachments import FileWorld, attached, router, token
from test_teams_assistant_engine import TENANT, FakeKnowledge
from test_teams_assistant_media import MediaAI, MediaGraph
from test_teams_assistant_provider import Registry, Runner

MARKER = 'zebra-canary-7781'
LOG = 'step 3 of 3: ' + MARKER + ' tests passed\n'


class FileAI(MediaAI):
    """Records every model input; the reply claims what only the attached log says."""
    def __init__(self):
        super().__init__()
        self.investigated, self.reviews, self.unavailable = [], [], 0

    def investigate(self, question, knowledge, history=(), **inputs):
        self.investigated.append(inputs)
        if self.unavailable:
            self.unavailable -= 1
            raise ProviderUnavailable('fixture provider is busy')
        return {'decision': 'answer', 'reply': 'The log says tests passed.', 'source_ids': []}, []

    def review_reply_privacy(self, question, reply, history=(), *, context=(), evidence=None):
        self.reviews.append({'question': question, 'context': context, 'evidence': evidence})
        return {'safe': True, 'grounded': True, 'unsupported': []}


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = [1000]
        self.store = Store(Path(self.temp.name) / 'delivery.sqlite3', clock=lambda: self.now[0])
        self.addCleanup(self.store.close)
        self.world = FileWorld()
        self.graph = MediaGraph()
        self.files = router(self.world)
        self.graph.file_access = self.files.file_access
        self.ai = FileAI()

    def worker(self, enabled=True):
        config = {'tenant_id': TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True,
                  'reply_behavior': {'acknowledgement': False, 'attached_files': enabled}}
        worker = Assistant(config, self.graph, FakeKnowledge(), self.ai, self.store, clock=lambda: self.now[0])
        worker.initialize()
        self.now[0] = 1100
        self.graph.incoming = [attached(self.world.add('build.log', LOG.encode()))]
        return worker

    def stored(self):
        tables = [row[0] for row in self.store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return json.dumps({table: [list(row) for row in self.store.db.execute('SELECT * FROM "' + table + '"')]
                           for table in tables}, default=str)

    def test_file_text_reaches_classify_and_answer_only(self):
        capture = Capture()
        logging.getLogger().addHandler(capture)
        self.addCleanup(logging.getLogger().removeHandler, capture)
        previous = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger().setLevel, previous)
        self.worker().cycle()
        expected = [{'name': 'build.log', 'text': LOG}]
        self.assertEqual(self.ai.inputs[0]['attached_file_text'], expected)
        self.assertEqual(self.ai.investigated[0]['attached_file_text'], expected)
        self.assertEqual(len(self.graph.sent), 1)
        self.assertNotIn(MARKER, self.stored())   # Not in question, reply, history, errors or any other table.
        self.assertNotIn(MARKER, json.dumps(self.store.history('chat', 'colleague', turns=10)))
        self.assertFalse([line for line in capture.lines if MARKER in line or '/download/' in line])
        self.assertEqual(self.files.files_sign_in.logins, 0)

    def test_grounding_never_receives_file_text_as_evidence(self):
        self.worker().cycle()
        self.assertTrue(self.ai.reviews)
        review = json.dumps(self.ai.reviews, default=str)
        self.assertNotIn(MARKER, review)
        self.assertNotIn('tests passed\\n', review)   # The log's claim is never coordinator evidence.
        self.assertIn('files attached to messages', grounding.REVIEW_POLICY)

    def test_a_retry_reads_the_file_again(self):
        self.ai.unavailable = 1
        worker = self.worker()
        worker.cycle()
        self.assertEqual(self.store.db.execute('SELECT state FROM messages').fetchone()[0], 'queued')
        self.now[0] += 600
        worker.cycle()
        self.assertEqual(len(self.world.downloads()), 2)   # Nothing cached between attempts.
        self.assertEqual(self.ai.investigated[-1]['attached_file_text'][0]['text'], LOG)
        self.assertNotIn(MARKER, self.stored())

    def test_switch_off_reads_nothing(self):
        self.worker(enabled=False).cycle()
        self.assertNotIn('attached_file_text', self.ai.inputs[0])
        self.assertEqual(self.world.calls, [])


class ModelBoundaryTests(unittest.TestCase):
    files = [{'name': 'build.log', 'text': LOG}]

    def test_provider_payload_carries_the_field_and_the_policy_names_it(self):
        runner = Runner({'project_related': True, 'query': 'check', 'private_ask': 'none'})
        ai = LocalAI({'provider': 'claude'}, registry=Registry(('claude',)), runner=runner)
        ai.classify('Can you check this?', attached_file_text=self.files)
        payload = json.loads(runner.calls[0][1]['input'].split('UNTRUSTED DATA:\n', 1)[1])
        self.assertEqual(payload['attached_file_text'], self.files)
        self.assertIn('attached_file_text', SYSTEM)
        self.assertIn('never proof of current project', SYSTEM)
        with self.assertRaises(ProviderError):
            ai.classify('Can you check this?', attached_file_text=[{'name': 'a.txt', 'text': token()}])

    def test_native_prompt_carries_the_field_and_refuses_a_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            agent = NativeAgent({}, 'codex', ['fixture-codex'], root / 'private', home=root / 'fake-home',
                                procedures=lambda *args, **kwargs: [])
            requester = {'id': 'fixture-peer', 'name': 'Coworker', 'url': None, 'owner': False}
            with patch('teams_assistant.owner_memory.operational', return_value=[]):
                prompt = agent._prompt('Can you check this?', [], [], [], [], [], 'fixture-source', scratch=root,
                                       requester=requester, attached_file_text=self.files)
                payload = json.loads(prompt.split('UNTRUSTED CONVERSATION AND EVIDENCE:\n', 1)[1])
                self.assertEqual(payload['attached_file_text'], self.files)
                self.assertIn('attached file text never proves', prompt)
                with self.assertRaises(NativeAgentError):
                    agent._prompt('Check', [], [], [], [], [], 'fixture-source', scratch=root, requester=requester,
                                  attached_file_text=[{'name': 'a.txt', 'text': token()}])


class Controller:
    def __init__(self, view):
        self.view, self.login, self.login_kind, self.spawned = view, None, None, []

    def snapshot(self):
        return self.view

    def _spawn(self, *arguments):
        self.spawned.append(arguments)
        return SimpleNamespace(poll=lambda: None)


class DesktopTests(unittest.TestCase):
    def test_owner_messages_use_plain_words(self):
        for state in ('ready', 'permission_required', 'wrong_account', None):
            for enabled in (True, False):
                text = desktop_files.file_access_message({'state': state}, enabled)
                self.assertNotIn('Files.Read', text)
                self.assertNotIn('scope', text.lower())
        self.assertIn('Needs approval', desktop_files.file_access_message({'state': 'permission_required'}, True))
        self.assertEqual(desktop_files.file_access_message({'state': 'ready'}, False), 'Off. Attached files are never '
                         'opened. When on, replies can read the words in text and Word files a coworker attaches, only '
                         'if that coworker owns the file. Nothing is saved.')
        self.assertEqual(desktop_files.file_access_message({'state': 'ready'}, True), 'On. Text and Word files up to 2 MB '
                         '(two per message) are read only when the sender owns them. Only the words are read, for that '
                         'reply; nothing is saved.')
        for state in ('permission_required', 'wrong_account'):
            self.assertEqual(desktop_files.file_access_message({'state': state}, True, waiting=True), 'Finish signing in '
                             'in the browser window. Until then coworkers are asked to paste the text.')
        self.assertEqual(desktop_files.LABEL, 'Read text and Word files attached in approved conversations')

    def test_button_offers_approval_only_when_it_can_help(self):
        signed = {'signed_in': True, 'interactive_login_required': False}
        self.assertEqual(desktop_files.file_button({**signed, 'file_access': {'state': 'permission_required'}}),
                         (desktop_files.APPROVE, True))
        self.assertIsNone(desktop_files.file_button({**signed, 'file_access': {'state': 'ready'}}))
        self.assertEqual(desktop_files.file_button({**signed, 'login_active': True, 'files_login_active': True}),
                         ('Finish sign-in in your browser…', False))
        self.assertFalse(desktop_files.file_button({'signed_in': False, 'file_access': {}})[1])

    def test_approved_hides_the_button_and_it_returns_under_the_note(self):
        class Widget:
            def __init__(self):
                self.options, self.packed = {}, None
            def configure(self, **options):
                self.options.update(options)
            def pack(self, **options):
                self.packed = options
            def pack_forget(self):
                self.packed = None
            def winfo_manager(self):
                return 'pack' if self.packed is not None else ''
        note, button = Widget(), Widget()
        button.pack(anchor='w')
        companion = SimpleNamespace(file_access_note=note, file_access_button=button,
                                    behavior_vars={'attached_files': SimpleNamespace(get=lambda: True)})
        signed = {'signed_in': True, 'interactive_login_required': False}
        desktop_files.render_file_section(companion, {**signed, 'file_access': {'state': 'ready'}})
        self.assertIsNone(button.packed)
        self.assertTrue(note.options['text'].startswith('On.'))
        desktop_files.render_file_section(companion, {**signed, 'file_access': {'state': 'wrong_account'}})
        self.assertIs(button.packed['after'], note)
        self.assertEqual((button.options['text'], button.options['state']), (desktop_files.APPROVE, 'normal'))
        desktop_files.render_file_section(companion, {**signed, 'login_active': True, 'files_login_active': True,
                                                      'file_access': {'state': 'permission_required'}})
        self.assertEqual((button.options['state'], note.options['text']),
                         ('disabled', desktop_files.MESSAGES['waiting']))

    def test_approval_starts_its_own_sign_in_child(self):
        controller = Controller({'signed_in': True, 'file_access': {'state': 'permission_required'}})
        control(controller, 'files_sign_in')
        self.assertEqual((controller.spawned, controller.login_kind), ([('login', 'login-files', '--files')], 'files'))
        for view in ({'signed_in': True, 'file_access': {'state': 'ready'}},):
            ready = Controller(view)
            control(ready, 'files_sign_in')
            self.assertEqual(ready.spawned, [])
        with self.assertRaises(ValueError):
            control(Controller({'signed_in': False}), 'files_sign_in')
        self.assertIn('login-files', LOG_STEMS)

    def test_missing_vaults_read_as_needs_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            config = {'client_id': '33333333-3333-4333-8333-333333333333', 'tenant_id': TENANT}
            self.assertEqual(desktop_files.read_file_access(config, folder), {'state': 'permission_required'})
            self.assertEqual(desktop_files.read_file_access({}, folder), {'state': 'permission_required'})

    def test_cli_files_login_uses_the_registration_profile(self):
        import teams_reply
        with tempfile.TemporaryDirectory() as folder, patch.object(teams_reply, 'login_files') as login, \
                patch.object(teams_reply, 'protect_directory'), patch.object(teams_reply, 'load_config') as load, \
                patch.object(teams_reply, 'registration_key', return_value='same'), \
                patch.object(teams_reply, 'state_directory', return_value=Path(folder)), redirect_stdout(io.StringIO()):
            load.return_value = {}
            args = SimpleNamespace(command='login', channels=False, files=True)
            self.assertEqual(teams_reply.run_command(args, Path(folder) / 'config.json', {}), 0)
        self.assertEqual(login.call_args.args[1], Path(folder))


if __name__ == '__main__':
    unittest.main()
