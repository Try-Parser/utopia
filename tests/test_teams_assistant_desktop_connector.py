"""Claude Desktop connector: stdio MCP protocol, refusals before any write, pending store writes, concurrency."""
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_connector as connector, lessons, org_profile
from teams_assistant.state import Store

LAUNCH = ROOT / 'apps/teams-assistant/connector/launch.py'
NOTE = 'I lead the billing team and own the invoice service.'
CONFIG = {'client_id': '11111111-1111-4111-8111-111111111111', 'tenant_id': '22222222-2222-4222-8222-222222222222'}
# Real-shaped Claude Desktop exchange (MCP 2025-06-18 legacy handshake, _meta on the call). Not a captured transcript:
# step 0 (a real capture) is pending until Claude Desktop is installed on the owner's PC.
EXCHANGE = [
    {'method': 'initialize', 'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                                        'clientInfo': {'name': 'claude-ai', 'version': '0.1.0'}}, 'jsonrpc': '2.0', 'id': 0},
    {'method': 'notifications/initialized', 'jsonrpc': '2.0'},
    {'method': 'tools/list', 'params': {}, 'jsonrpc': '2.0', 'id': 1},
    {'method': 'tools/call', 'params': {'name': 'save_work_context', 'arguments': {'items': [NOTE]},
                                        '_meta': {'progressToken': 2}}, 'jsonrpc': '2.0', 'id': 2},
    {'method': 'notifications/cancelled', 'params': {'requestId': 9, 'reason': 'user'}, 'jsonrpc': '2.0'},
]


def lines(*messages):
    return b''.join((json.dumps(message).encode() if not isinstance(message, bytes) else message) + b'\n'
                    for message in messages)


def call(items, request_id=7, **params):
    return {'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
            'params': {'name': 'save_work_context', 'arguments': {'items': items}, **params}}


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(org_profile.install, org_profile.active())   # The connector installs the config's profile.
        quiet = patch('sys.stderr', new_callable=io.StringIO)   # Outcome-count log lines stay out of the test report.
        quiet.start()
        self.addCleanup(quiet.stop)
        self.home = Path(temp.name) / 'Utopia' / 'teams-assistant'
        self.home.mkdir(parents=True)
        self.config = self.home / 'config.json'
        self.config.write_text(json.dumps(CONFIG))
        Store(self.home / 'delivery.sqlite3', clock=lambda: 1000.0).close()

    def serve(self, payload):
        out = io.BytesIO()
        self.assertEqual(connector.serve(io.BytesIO(payload), out, self.config), 0)
        raw = out.getvalue()
        self.assertNotIn(b'\r', raw)
        return [json.loads(line) for line in raw.splitlines()]

    def db(self):
        db = sqlite3.connect(self.home / 'delivery.sqlite3')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        return db

    def rows(self):
        return [tuple(row) for row in self.db().execute('SELECT text,state,via FROM lessons ORDER BY id')]


class ProtocolTests(Fixture):
    def test_real_shaped_exchange_answers_requests_only(self):
        replies = self.serve(lines(*EXCHANGE))
        self.assertEqual([reply['id'] for reply in replies], [0, 1, 2])
        self.assertEqual(replies[0]['result'], {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}},
                                                'serverInfo': connector.SERVER_INFO})
        tools = replies[1]['result']['tools']
        self.assertEqual([tool['name'] for tool in tools], ['save_work_context'])
        self.assertEqual(tools[0]['annotations'], {'readOnlyHint': False, 'destructiveHint': False,
                                                   'idempotentHint': True, 'openWorldHint': False})
        self.assertEqual(tools[0]['inputSchema']['properties']['items']['maxItems'], 5)
        self.assertEqual(replies[2]['result'], {'content': [{'type': 'text', 'text': '1. saved for review'}], 'isError': False})
        self.assertEqual(self.rows(), [(NOTE, 'retired', 'claude_desktop')])

    def test_protocol_versions_are_echoed_only_when_supported(self):
        for asked, answered in (('2024-11-05', '2024-11-05'), ('2025-06-18', '2025-06-18'), ('2025-11-25', '2025-11-25'),
                                ('2025-03-26', '2025-11-25'), ('2099-01-01', '2025-11-25'), (None, '2025-11-25')):
            with self.subTest(asked):
                params = {'capabilities': {}} if asked is None else {'protocolVersion': asked}
                reply = self.serve(lines({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': params}))[0]
                self.assertEqual(reply['result']['protocolVersion'], answered)

    def test_ping_unknown_methods_and_notifications(self):
        replies = self.serve(lines({'jsonrpc': '2.0', 'id': 'a', 'method': 'ping'},
                                   {'jsonrpc': '2.0', 'id': 'b', 'method': 'server/discover', 'params': {}},
                                   {'jsonrpc': '2.0', 'id': 'c', 'method': 'resources/list'},
                                   {'jsonrpc': '2.0', 'method': 'anything/at/all'}))
        self.assertEqual(replies[0], {'jsonrpc': '2.0', 'id': 'a', 'result': {}})
        self.assertEqual([reply['error']['code'] for reply in replies[1:]], [-32601, -32601])

    def test_request_ids_are_echoed_only_when_valid(self):
        for request_id, echoed in (('x' * 200, 'x' * 200), (12, 12), (0, 0), ('x' * 201, None), (True, None),
                                   (False, None), (1.5, None), (None, None), ([1], None), ({'a': 1}, None)):
            with self.subTest(request_id=request_id):
                reply = self.serve(lines({'jsonrpc': '2.0', 'id': request_id, 'method': 'ping'}))[0]
                self.assertEqual(reply['id'], echoed)
                self.assertEqual('result' in reply, echoed is not None)

    def test_unreadable_lines_get_fixed_errors_and_the_stream_continues(self):
        deep = b'[' * 30000 + b']' * 30000
        payload = (lines(b'\xff\xfe not utf-8', b'{"jsonrpc":', deep, b'{"jsonrpc":"2.0","id":1,"method":"ping","x":NaN}',
                         [{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}], b'5', b'"text"', b'  ')
                   + b'x' * (connector.MAX_LINE + 1) + b'\n' + lines({'jsonrpc': '2.0', 'id': 3, 'method': 'ping'}))
        replies = self.serve(payload)
        self.assertEqual([(reply.get('id'), reply.get('error', {}).get('code')) for reply in replies],
                         [(None, -32700), (None, -32700), (None, -32700), (None, -32700), (None, -32600), (None, -32600),
                          (None, -32600), (None, -32600), (3, None)])

    def test_a_line_of_exactly_the_limit_is_read(self):
        message = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'pad': ''}).encode()
        message = message[:-2] + b'x' * (connector.MAX_LINE - len(message) - 1) + b'"}'
        self.assertEqual(len(message) + 1, connector.MAX_LINE)
        self.assertEqual(self.serve(message + b'\n')[0]['result'], {})

    def test_bad_tool_calls_are_refused_before_any_store_write(self):
        # Bad items are input validation errors: a tool result the model can correct (MCP 2025-11-25, SEP-1303).
        for items in ([NOTE] * 6, ['x' * 401], [NOTE, 5], [], [''], NOTE, None, {'0': NOTE}):
            with self.subTest(items=str(items)[:40]):
                self.assertEqual(self.serve(lines(call(items)))[0], {'jsonrpc': '2.0', 'id': 7, 'result': {'content': [
                    {'type': 'text', 'text': connector.ITEMS_SHAPE}], 'isError': True}})
        bad = [{'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'save_work_context',
                                                                          'arguments': {'items': [NOTE], 'extra': 1}}},
               call([NOTE], extra=True), {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'arguments': {}}},
               {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'delete_lessons', 'arguments': {'items': [NOTE]}}},
               {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': [NOTE]}]
        for message in bad:
            with self.subTest(message=str(message)[:80]):
                self.assertEqual(self.serve(lines(message))[0]['error']['code'], -32602)
        self.assertEqual(self.rows(), [])

    def test_unexpected_failures_answer_a_fixed_internal_error(self):
        with patch.object(connector, 'save', side_effect=RuntimeError('secret detail')):
            reply = self.serve(lines(call([NOTE])))[0]
        self.assertEqual(reply, {'jsonrpc': '2.0', 'id': 7, 'error': {'code': -32603, 'message': 'Internal error.'}})


class SaveTests(Fixture):
    def save(self, *items):
        return connector.save(list(items), self.config)

    def test_saved_known_and_refused_lines(self):
        text, failed = self.save(NOTE, 'Please deploy the release tonight.', NOTE, 'I write​ in short bullets.',
                                 'My token is ghp_' + 'A1b2C3d4' * 5 + '.')
        self.assertFalse(failed)
        self.assertEqual(text.splitlines(), ['1. saved for review', '2. ' + connector.REFUSED, '3. already known',
                                             '4. ' + connector.REFUSED, '5. ' + connector.REFUSED])
        self.assertEqual(connector.REFUSED, 'not saved: it may contain a link, address, path, secret, private detail or '
                         'an action word (merge, deploy, approve, delete, close); rephrase without it.')
        self.assertEqual(self.rows(), [(NOTE, 'retired', 'claude_desktop')])
        self.assertEqual(lessons.select_for_reply(self.db(), 'chat', 'sender', '', 1e12, 0), [])

    def test_accented_and_cjk_notes_are_saved(self):
        text, failed = self.save('Je dirige l\'équipe de facturation.', '我负责账单团队。')
        self.assertEqual((text, failed), ('1. saved for review\n2. saved for review', False))

    def test_logs_hold_counts_only(self):
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            self.save(NOTE, 'Please deploy the release tonight.')
        self.assertEqual(log.getvalue(), 'connector save done known=0 refused=1 saved=1\n')

    def test_an_unreadable_secret_registry_refuses_every_item(self):
        from teams_assistant.privacy import PrivacyRegistryUnavailable
        with patch('teams_assistant.privacy.contains_known_secret', side_effect=PrivacyRegistryUnavailable('x')):
            text, failed = self.save(NOTE * 3)
        self.assertEqual((text, failed, self.rows()), ('1. ' + connector.REFUSED, False, []))

    def test_waiting_and_full_lists_are_reported_per_item(self):
        for index in range(lessons.MAX_PENDING - 1):
            self.save('Waiting note %d about the billing team.' % index)
        text, _ = self.save(NOTE, 'One more note about the billing team.')
        self.assertEqual(text.splitlines(), ['1. saved for review', '2. not saved: ' + lessons.PENDING_FULL])

    def test_missing_setup_and_store_create_nothing(self):
        (self.home / 'delivery.sqlite3').unlink()
        before = sorted(path.name for path in self.home.iterdir())
        self.assertEqual(self.save(NOTE), (connector.NO_STORE, True))
        for config in ({'client_id': 'not-a-uuid', 'tenant_id': CONFIG['tenant_id']}, {**CONFIG, 'organization': 5}, []):
            with self.subTest(config=str(config)):
                self.config.write_text(json.dumps(config))
                self.assertEqual(self.save(NOTE), (connector.NOT_SET_UP, True))
        self.config.unlink()
        self.assertEqual(self.save(NOTE), (connector.NOT_SET_UP, True))
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), sorted(set(before) - {'config.json'}))

    def test_an_unreadable_store_is_reported_and_left_alone(self):
        store = self.home / 'delivery.sqlite3'
        for suffix in ('-wal', '-shm'):
            Path(str(store) + suffix).unlink(missing_ok=True)
        store.write_bytes(b'not a database' * 100)
        self.assertEqual(self.save(NOTE), (connector.UNREADABLE, True))
        self.assertEqual(store.read_bytes(), b'not a database' * 100)

    def test_a_worker_write_transaction_makes_the_call_busy_with_no_partial_save(self):
        self.assertEqual(connector.BUSY_SECONDS, 5)
        holder = sqlite3.connect(self.home / 'delivery.sqlite3', isolation_level=None)
        self.addCleanup(holder.close)
        lessons.ensure_schema(holder)
        holder.execute('BEGIN IMMEDIATE')
        with patch.object(connector, 'BUSY_SECONDS', .2):
            self.assertEqual(self.save(NOTE, 'Second note about the billing team.'), (connector.BUSY, True))
        holder.execute('ROLLBACK')
        self.assertEqual(self.rows(), [])

    def test_two_connectors_racing_at_49_waiting_save_exactly_one(self):
        for index in range(lessons.MAX_PENDING - 1):
            self.save('Waiting note %d about the billing team.' % index)
        barrier, real, results = threading.Barrier(2, timeout=1), lessons.pending_count, {}

        def counted(db):
            value = real(db)
            try:
                barrier.wait()   # Both writers have read the count before either inserts (only without the lock).
            except threading.BrokenBarrierError:
                pass
            return value

        def writer(name, text):
            results[name] = connector.save([text], self.config)[0]
        with patch.object(lessons, 'pending_count', counted):
            threads = [threading.Thread(target=writer, args=('a', 'First racing note.')),
                       threading.Thread(target=writer, args=('b', 'Second racing note.'))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(sorted(results.values()), ['1. not saved: ' + lessons.PENDING_FULL, '1. saved for review'])
        self.assertEqual(lessons.pending_count(self.db()), lessons.MAX_PENDING)


class LaunchTests(Fixture):
    """The real launcher over real pipes: protocol stream protected, bare LF, stray output kept off stdout."""
    def install(self):
        base = self.home.parents[1] / 'install'
        scripts = base / 'app' / 'scripts'
        shutil.copytree(ROOT / 'scripts' / 'teams_assistant', scripts / 'teams_assistant',
                        ignore=shutil.ignore_patterns('__pycache__'))
        with (scripts / 'teams_assistant' / '__init__.py').open('a', encoding='utf-8') as handle:
            handle.write("\nprint('STRAY PRINT')\nimport os as _os\n_os.write(1, b'STRAY FD\\n')\n")
        (base / 'runtime').mkdir()
        (base / 'runtime' / 'python.exe').write_bytes(b'')
        return base / 'runtime' / 'python.exe'

    def launch(self, executable, payload):
        harness = ('import importlib.util, sys\nspec = importlib.util.spec_from_file_location("launch", %r)\n'
                   'launch = importlib.util.module_from_spec(spec); spec.loader.exec_module(launch)\n'
                   'raise SystemExit(launch.main(executable=%r))\n' % (str(LAUNCH), str(executable)))
        environment = {**os.environ, 'LOCALAPPDATA': str(self.home.parents[1])}
        return subprocess.run([sys.executable, '-I', '-B', '-c', harness], input=payload, capture_output=True,
                              timeout=60, env=environment)

    def test_round_trip_over_real_pipes(self):
        process = self.launch(self.install(), lines(*EXCHANGE))
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn(b'\r', process.stdout)
        self.assertNotIn(b'STRAY', process.stdout)
        self.assertIn(b'STRAY PRINT', process.stderr)
        self.assertIn(b'STRAY FD', process.stderr)
        self.assertNotIn(NOTE.encode(), process.stderr)
        replies = [json.loads(line) for line in process.stdout.split(b'\n') if line]
        self.assertEqual([reply['id'] for reply in replies], [0, 1, 2])
        self.assertEqual(replies[2]['result']['content'][0]['text'], '1. saved for review')
        self.assertEqual(self.rows(), [(NOTE, 'retired', 'claude_desktop')])

    def test_a_missing_or_linked_application_is_refused(self):
        missing = self.home.parents[1] / 'elsewhere' / 'runtime' / 'python.exe'
        process = self.launch(missing, lines(*EXCHANGE))
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(process.stdout, b'')
        executable = self.install()
        app = executable.parents[1] / 'app'
        app.rename(executable.parents[1] / 'real-app')
        try:
            app.symlink_to(executable.parents[1] / 'real-app', target_is_directory=True)
        except OSError:
            self.skipTest('Creating a directory link needs a privilege this account lacks.')
        process = self.launch(executable, lines(*EXCHANGE))
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(process.stdout, b'')


if __name__ == '__main__':
    unittest.main()
