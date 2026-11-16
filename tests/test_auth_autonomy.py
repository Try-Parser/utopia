"""Both saved providers inform authorized access recovery without leaking credentials."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import owner_memory


class AuthAutonomyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.roots = [self.base / 'projects']
        note = self.roots[0] / 'p' / 'memory' / 'console-login-otp-via-outlook.md'
        note.parent.mkdir(parents=True)
        note.write_text('---\nname: console-login-otp-via-outlook\ndescription: Authorized Console OTP login\n---\n'
                        'Use only the existing authorized work session.', encoding='utf-8')
        os.utime(note, (10, 10))
        self.database = self.base / 'memories_1.sqlite'
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE stage1_outputs(thread_id TEXT,rollout_slug TEXT,raw_memory TEXT,'
                       'rollout_summary TEXT,source_updated_at INTEGER)')
            db.execute('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',
                       ('safe', 'codex-sso-reconnect', 'Use the saved authorized SSO renewal then recheck work identity.',
                        'SSO reconnect method', 10))
            db.execute('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',
                       ('unsafe', 'codex-otp-secret', 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789',
                        'OTP login', 10))

    def test_golden_both_providers_freshness_taint_and_budget(self):
        path = ROOT / 'apps/teams-assistant/auth-autonomy.contract.json'
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         '53a15ec3b0f3f490e3403d0b5e2d1e8e6d2baf4c902dcde9d6c92e8342c66545')
        for vector in json.loads(path.read_text())['golden']:
            with self.subTest(vector=vector['id']):
                taint_file = self.base / (vector['id'] + '.json')
                if vector['taint_codex']:
                    record = next(row for row in owner_memory._codex_records(self.database)
                                  if row['name'] == 'codex-sso-reconnect')
                    taint_file.write_text(json.dumps([[record['path'], record['sha256']]]))
                selected = owner_memory.operational(roots=self.roots, codex_database=self.database,
                    taint_file=taint_file, before=vector['before'], budget=vector['budget'])
                self.assertEqual([row['name'] for row in selected], vector['expected'])
                self.assertLessEqual(len(json.dumps(selected, ensure_ascii=False).encode()), vector['budget'])

    def test_explicit_roots_never_read_real_codex_database(self):
        with patch.object(owner_memory, '_codex_database', side_effect=AssertionError('Real home lookup')):
            selected = owner_memory.operational(roots=self.roots, taint_file=self.base / 'taint.json')
        self.assertEqual([row['name'] for row in selected], ['console-login-otp-via-outlook'])

    def test_utf8_budget_includes_serialized_paths_and_caps_caller_budget(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            for number in range(20):
                db.execute('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',
                           (str(number), 'codex-sso-' + str(number), '\u754c' * 700, 'SSO login', 10))
        selected = owner_memory.operational(roots=[], codex_database=self.database,
            taint_file=self.base / 'taint.json', budget=1000000)
        self.assertTrue(selected)
        self.assertLessEqual(len(json.dumps(selected, ensure_ascii=False).encode()), 8192)
        for invalid in (True, '8192', -1, None):
            self.assertEqual(owner_memory.operational(roots=self.roots, budget=invalid), [])


if __name__ == '__main__':
    unittest.main()
