"""Offline reconnect scheduling, durable replay and safe live-progress scenarios."""
import hashlib
import importlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.recovery import Backoff, StatusPublisher
from teams_assistant.state import Store


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.now = 1000

    def contract(self):
        raw = (ROOT / 'apps/teams-assistant/recovery.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), 'f5695fe29461fef38ddac4d3a470c48f21492750e45125e364ff78b5c89acfea')
        return json.loads(raw)

    def test_backoff_golden_delays_honor_throttling_and_reset_after_recovery(self):
        vectors = self.contract()
        retry = Backoff(clock=lambda: self.now)
        for delay in vectors['retry_delays']:
            self.assertEqual(retry.fail(), delay)
            self.assertEqual(retry.next_attempt, self.now + delay)
        retry.recovered()
        self.assertEqual(retry.attempts, 0)
        self.assertEqual(retry.next_attempt, 0)
        self.assertTrue(retry.last_recovered_at)
        for vector in vectors['retry_after']:
            retry = Backoff(clock=lambda: self.now)
            self.assertEqual(retry.fail(vector['seconds']), vector['delay'])

    def test_events_are_fixed_bounded_and_heartbeat_does_not_access_worker_state(self):
        with StatusPublisher(self.root, {'running': True}, clock=lambda: self.now, heartbeat=.01) as publisher:
            publisher.publish({'delivery': {'sent': 2}}, phase='receiver')
            with self.assertRaises(ValueError):
                publisher.publish(phase='raw exception with private details')
            for _ in range(25):
                publisher.publish(phase='disconnected')
                publisher.publish(phase='reconnecting')
            self.now += 20
            time.sleep(.04)
            status = json.loads((self.root / 'status.json').read_text())
            self.assertEqual(len(status['events']), 40)
            self.assertTrue(all(set(event) == {'at', 'phase'} for event in status['events']))
            self.assertEqual(status['delivery'], {'sent': 2})
            self.assertTrue(status['at'].startswith('1970-01-01T00:17:00'))
        self.assertFalse(publisher.thread.is_alive())

    def test_recovery_reingestion_preserves_sent_ignored_and_uncertain_tombstones(self):
        store = Store(self.root / 'delivery.sqlite3', clock=lambda: self.now)
        self.addCleanup(store.close)
        store.bind('fixture-tenant', 'fixture-user', '1970-01-01T00:00:00Z')
        records = []
        for index, vector in enumerate(self.contract()['delivery_recovery']):
            record = {'id': str(index), 'sender': 'fixture-colleague', 'question': 'Fixture question',
                      'created': '1970-01-01T00:00:01Z', 'destination': {'kind': 'chat', 'chat_id': str(index)}}
            conversation = 'chat:' + str(index)
            store.ingest_event(conversation, [record])
            key = hashlib.sha256((conversation + '\0' + str(index)).encode()).hexdigest()
            store.update(key, vector['state'])
            records.append((conversation, record, key, vector))
        for conversation, record, key, vector in records:
            store.ingest(conversation, '1970-01-01T00:10:00Z', [record, record])
            self.assertEqual(store.get(key)['state'], vector['state'])
        self.assertEqual(len(store.pending(20)), 3)
        self.assertEqual(store.get_meta('started'), '1970-01-01T00:00:00Z')


if __name__ == '__main__':
    unittest.main()
