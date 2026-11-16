"""Connection debugging exposes counts and fixed phases, never conversations."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop_diagnostics import phase_label, read_diagnostics


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_missing_state_is_read_only_and_unknown_values_are_not_displayed(self):
        path = self.root/'not-created'
        report = read_diagnostics(path, {'phase':'RAW_PRIVATE_TEXT','error':'RAW_PRIVATE_TEXT',
            'events':[{'at':'1970-01-01T00:16:40Z','phase':'RAW_PRIVATE_TEXT','message':'RAW_PRIVATE_TEXT'}],
            'connection':{'notificationUrl':'RAW_PRIVATE_TEXT'}}, 1000, True, 'automatic')
        self.assertIn('Connection: Webhooks',report)
        self.assertIn('Waiting for a connection report',report)
        self.assertNotIn('RAW_PRIVATE_TEXT',report)
        self.assertFalse(path.exists())
        self.assertEqual(phase_label({'phase':{}}),'Waiting for a connection report')

    def test_counts_recovery_and_safe_event_labels_without_message_bodies(self):
        with sqlite3.connect(self.root/'delivery.sqlite3') as db:
            db.executescript('CREATE TABLE messages(key TEXT,state TEXT,question TEXT); CREATE TABLE progress(message_key TEXT,state TEXT);')
            db.executemany('INSERT INTO messages VALUES(?,?,?)',[
                ('a','prepared','PRIVATE_QUESTION'),('b','sent','PRIVATE_QUESTION'),('c','queued','PRIVATE_QUESTION')])
            db.execute("INSERT INTO progress VALUES('a','uncertain')")
        with sqlite3.connect(self.root/'notifications.sqlite3') as db:
            db.executescript('CREATE TABLE subscriptions(state TEXT,last_error TEXT); CREATE TABLE inbox(key TEXT);')
            db.executemany('INSERT INTO subscriptions VALUES(?,?)',[('active',None),('creating',None),('new','RAW_PRIVATE_ERROR')])
            db.execute("INSERT INTO inbox VALUES('private-id')")
        before = {p.name:p.read_bytes() for p in self.root.iterdir()}
        report = read_diagnostics(self.root, {'at':'1970-01-01T00:16:40Z','phase':'reconnecting',
            'recovery':{'attempts':2,'next_attempt':1060,'last_recovered_at':'1970-01-01T00:15:00Z'},
            'events':[{'at':'1970-01-01T00:15:00Z','phase':'relay','message':'PRIVATE_QUESTION'}]},1000,True,'automatic')
        self.assertIn('1 active · 2 pending · 1 need attention',report)
        self.assertIn('Queued notifications: 1',report)
        self.assertIn('Ready: 0',report)
        self.assertIn('Held for delivery review: 1',report)
        self.assertIn('Next retry: in 60 seconds',report)
        self.assertIn('Connecting the secure relay',report)
        for private in ('PRIVATE_QUESTION','RAW_PRIVATE_ERROR','private-id'):
            self.assertNotIn(private,report)
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.root.iterdir()})

    def test_stopped_worker_does_not_claim_old_listening_state_or_retry(self):
        report = read_diagnostics(self.root,{'phase':'listening','at':'1970-01-01T00:16:40Z',
            'recovery':{'attempts':2,'next_attempt':2000}},1000,False,'manual')
        self.assertIn('Status: Replies paused',report)
        self.assertIn('No active worker',report)
        self.assertNotIn('Status: Listening',report)
        self.assertNotIn('Next retry:',report)

    def test_corrupt_database_is_honest_without_raw_failure_details(self):
        (self.root/'delivery.sqlite3').write_text('PRIVATE_CORRUPT_DATA')
        report = read_diagnostics(self.root,{},1000,True,'automatic')
        self.assertIn('temporarily unavailable',report)
        self.assertNotIn('PRIVATE_CORRUPT_DATA',report)


if __name__=='__main__':
    unittest.main()
