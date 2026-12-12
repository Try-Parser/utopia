"""Claude Desktop connector replies: odd protocol versions and ids, refused versus already-known saves.

Fix round 1 for the connector (reviewer items 5-7 and the nits).
"""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_connector as connector, lessons, org_profile
from teams_assistant.state import Store

CONFIG = {'client_id': '11111111-1111-4111-8111-111111111111', 'tenant_id': '22222222-2222-4222-8222-222222222222'}


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(org_profile.install, org_profile.active())
        quiet = patch('sys.stderr', new_callable=io.StringIO)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.home = Path(temp.name)
        self.config = self.home / 'config.json'
        self.config.write_text(json.dumps(CONFIG))
        Store(self.home / 'delivery.sqlite3', clock=lambda: 1000.0).close()
        state = patch('teams_assistant.profiles.state_directory', return_value=self.home)
        state.start()
        self.addCleanup(state.stop)

    def reply(self, message):
        output = io.BytesIO()
        connector.serve(io.BytesIO(json.dumps(message).encode() + b'\n'), output, self.config)
        return json.loads(output.getvalue())


class ConnectorReplyTests(Fixture):
    def test_a_non_string_protocol_version_gets_the_latest(self):
        for asked in ([], {}, ['2025-06-18'], 3, None, True):
            with self.subTest(asked=asked):
                reply = self.reply({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': asked}})
                self.assertEqual(reply['result']['protocolVersion'], connector.LATEST)
        reply = self.reply({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        self.assertEqual(reply['result']['protocolVersion'], '2025-06-18')

    def test_ids_beyond_what_a_json_number_holds_exactly_are_refused(self):
        for request_id in (2 ** 53 + 1, -(2 ** 53) - 1, 10 ** 30):
            with self.subTest(request_id=request_id):
                self.assertEqual(self.reply({'jsonrpc': '2.0', 'id': request_id, 'method': 'ping'}),
                                 {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid request id.'}})
        for request_id in (2 ** 53, -(2 ** 53), 0, 'abc'):
            with self.subTest(request_id=request_id):
                self.assertEqual(self.reply({'jsonrpc': '2.0', 'id': request_id, 'method': 'ping'})['id'], request_id)

    def test_unknown_tools_and_wrong_keys_stay_protocol_errors(self):
        for params in ({'name': 'delete_lessons', 'arguments': {'items': ['x']}},
                       {'name': connector.NAME, 'arguments': {'items': ['x'], 'extra': 1}},
                       {'name': connector.NAME, 'arguments': {'items': ['x']}, 'extra': 1}):
            with self.subTest(params=params):
                reply = self.reply({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': params})
                self.assertEqual(reply['error']['code'], -32602)


class SaveOutcomeTests(Fixture):
    def test_a_note_add_drops_for_another_reason_is_refused_not_already_known(self):
        note = 'I own the payments runbook.'
        with patch.object(lessons, 'add', return_value=None):   # add's own filter refused it; no such sentence is stored.
            text, failed = connector.save([note], self.config)
        self.assertEqual((text, failed), ('1. ' + connector.REFUSED, False))
        connector.save([note], self.config)
        self.assertEqual(connector.save([note], self.config), ('1. ' + connector.KNOWN, False))   # A real duplicate.


if __name__ == '__main__':
    unittest.main()
