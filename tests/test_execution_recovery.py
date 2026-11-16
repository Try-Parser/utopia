"""Real private SQLite retirement, fresh admission and permanent no-replay fences."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import execution_recovery as recovery
from teams_assistant import execution_state as execution
from teams_assistant.action_state import ActionSession, ActionStateError, _database, release_native_startup
from teams_assistant.state import Store, InstanceLock


AUTHORIZATION = 'a' * 64
QUIESCENCE = 'b' * 64
CONTRACT_SHA256 = 'deb0fd86a0e2cefcc32e5773b2168d21b8f403d7c7433efa23837568f57de03b'


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def profile(self, name):
        root = self.root / name
        root.mkdir()
        config = root / 'config.json'
        config.write_text(json.dumps({'client_id': '11111111-1111-4111-8111-111111111111',
                                     'tenant_id': '22222222-2222-4222-8222-222222222222'}))
        store = Store(root / 'delivery.sqlite3')
        self.addCleanup(store.close)
        actions = root / 'actions'
        self.assertEqual(store.initialize_execution_state(actions)['availability'], 'complete')
        return config, store, actions

    def message(self, store, identity, *, sender='owner', conversation='chat-one', parent=None):
        store.ingest_event(conversation, [{'id': identity, 'sender': sender,
            'question': 'Please investigate this current work request.',
            'created': '2026-11-06T00:00:00Z', 'parent_key': parent,
            'destination': {'kind': 'chat', 'chat_id': conversation}}])
        return store.db.execute('SELECT key FROM messages WHERE source_id=? AND conversation=?',
                                (identity, conversation)).fetchone()[0]

    def held(self, store, actions, identity='old', *, kind='native'):
        key = self.message(store, identity)
        store.update(key, 'rejected', last_error='Historical run was held.')
        ref = hashlib.sha256(key.encode()).hexdigest()
        metadata = {'provider': 'claude', 'run': 'c' * 24, 'workspace': 'd' * 64} if kind == 'native' else {}
        with _database(actions) as db:
            with db:
                db.execute('INSERT INTO attempts(request,created,mode) VALUES (?,?,?)',
                           (ref, 1000, 'native' if kind == 'native' else 'controlled'))
                db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,updated,reason) VALUES (?,?,?,?,?,?,?)',
                           (ref, 1, kind, 'held', json.dumps(metadata), 1000, 'orphaned_pending: unknown prior result'))
        return key, ref

    def retire(self, config, refs):
        plan = recovery.plan_retirement(config, refs, AUTHORIZATION)
        result = recovery.apply_retirement(config, plan, QUIESCENCE)
        self.assertEqual(result['status'], 'retired_unknown')
        self.assertFalse(result['replay_permitted'])
        return plan

    def original_rows(self, actions):
        with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
            return {table: db.execute('SELECT * FROM ' + table + ' ORDER BY request').fetchall()
                    for table in ('attempts', 'actions')}

    def corrupt_record(self, actions, mutation):
        with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
            db.execute('DROP TRIGGER execution_retirements_update')
            row = db.execute('SELECT request_ref,record FROM execution_retirements').fetchone()
            value = json.loads(row[1]);mutation(value)
            db.execute('UPDATE execution_retirements SET record=? WHERE request_ref=?', (json.dumps(value), row[0]))
            db.execute(recovery._trigger_definitions()['execution_retirements_update'])
            db.commit()

    def test_versioned_contract_vectors_drive_real_database_admission(self):
        payload = (ROOT / 'apps/teams-assistant/execution-recovery.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), CONTRACT_SHA256)
        contract = json.loads(payload)
        self.assertEqual(contract['version'], 1)
        for vector in contract['cases']:
            with self.subTest(vector=vector['id']):
                config, store, actions = self.profile(vector['id'])
                old, ref = self.held(store, actions)
                existing = self.message(store, 'existing')
                if vector['retired']:
                    self.retire(config, [ref])
                case = vector['current']
                current = (old if case == 'original' else existing if case == 'before_boundary'
                    else self.message(store, 'fresh', sender='other' if case == 'other_sender' else 'owner',
                        conversation='chat-two' if case == 'other_chat' else 'chat-one',
                        parent=old if case == 'retired_dependency' else None))
                if case in ('new_hold', 'controlled_hold'):
                    self.held(store, actions, 'new-uncertainty', kind='native' if case == 'new_hold' else 'edit')
                elif case == 'uncertain_send':
                    pending = self.message(store, 'uncertain-reply');store.update(pending, 'uncertain')
                elif case == 'uncertain_progress':
                    pending = self.message(store, 'uncertain-progress')
                    with store.db:
                        store.db.execute('INSERT INTO progress(message_key,conversation,reply,state,updated) VALUES (?,?,?,?,?)',
                                         (pending, 'chat-one', 'Progress pending.', 'uncertain', 1000))
                elif case == 'corrupt_witness':
                    self.corrupt_record(actions, lambda value: value.update(ingestion_boundary=0))
                elif case == 'changed_action':
                    with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
                        db.execute('DROP TRIGGER execution_retired_actions_update')
                        db.execute("UPDATE actions SET reason='changed historical reason'")
                        db.execute(recovery._trigger_definitions()['execution_retired_actions_update']);db.commit()
                elif case == 'changed_registration':
                    with store.db:store.db.execute("UPDATE metadata SET value=? WHERE key='execution_epoch'", ('e' * 64,))
                elif case == 'missing_witness':
                    with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
                        db.execute('DROP TABLE execution_retirements');db.commit()
                context = execution.inspect_context(actions, current, 'other' if case == 'other_sender' else 'owner')
                self.assertEqual(context['read_only'], vector['read_only'])
                if not vector['read_only'] and case == 'fresh':
                    self.assertEqual(context['retired_unknowns'][0]['outcome'], 'unknown')
                    self.assertFalse(context['retired_unknowns'][0]['resume_permitted'])

    def test_four_old_runs_are_preserved_and_fresh_native_work_can_start(self):
        config, store, actions = self.profile('four-old-runs')
        retired = [self.held(store, actions, 'old-' + str(index)) for index in range(4)]
        before = self.original_rows(actions)
        plan = self.retire(config, [ref for _, ref in retired])
        self.assertEqual(self.original_rows(actions), before)
        current = self.message(store, 'fresh-verification')
        context = execution.inspect_context(actions, current, 'owner')
        self.assertFalse(context['read_only'])
        self.assertEqual(len(context['retired_unknowns']), 4)
        session = ActionSession(actions, current, mode='native')
        self.assertTrue(session.active)
        for key, _ in retired:
            self.assertTrue(execution.inspect_context(actions, key, 'owner')['read_only'])
            with self.assertRaises((ActionStateError, execution.ExecutionStateError)):
                ActionSession(actions, key, mode='native')
            self.assertFalse(release_native_startup(actions, key))
        directory = config.parent / 'execution-recovery-backups' / plan['operation']
        attempts = list(directory.iterdir())
        self.assertEqual(len(attempts), 1)
        directory = attempts[0]
        self.assertTrue((directory / 'delivery.sqlite3').is_file())
        self.assertTrue((directory / 'actions.sqlite3').is_file())
        with closing(sqlite3.connect(directory / 'actions.sqlite3')) as saved:
            self.assertEqual(saved.execute('SELECT COUNT(*) FROM actions').fetchone()[0], 4)

    def test_duplicate_apply_is_idempotent_and_never_moves_fresh_boundary(self):
        config, store, actions = self.profile('idempotent')
        old, ref = self.held(store, actions)
        plan = self.retire(config, [ref])
        self.message(store, 'new-message-after-recovery')
        result = recovery.apply_retirement(config, plan, 'c' * 64)
        self.assertEqual(result['status'], 'already_retired')
        again = recovery.plan_retirement(config, [ref], AUTHORIZATION, operation=plan['operation'])
        self.assertEqual(again['ingestion_boundary'], plan['ingestion_boundary'])
        with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM execution_retirements').fetchone()[0], 1)

    def test_running_desktop_or_worker_excludes_administrative_mutation(self):
        for lock_name in ('desktop.lock', 'worker.lock'):
            with self.subTest(lock=lock_name):
                config, store, actions = self.profile(lock_name)
                _, ref = self.held(store, actions)
                plan = recovery.plan_retirement(config, [ref], AUTHORIZATION)
                before = self.original_rows(actions)
                with InstanceLock(config.parent / lock_name):
                    with self.assertRaises(recovery.RecoveryError):
                        recovery.apply_retirement(config, plan, QUIESCENCE)
                self.assertEqual(self.original_rows(actions), before)
                with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='execution_retirements'").fetchone())

    def test_queued_or_pending_or_controlled_or_uncertain_work_cannot_be_retired(self):
        for case in ('queued', 'pending', 'controlled', 'uncertain'):
            with self.subTest(case=case):
                config, store, actions = self.profile(case)
                old, ref = self.held(store, actions, kind='edit' if case == 'controlled' else 'native')
                if case in ('queued', 'uncertain'):store.update(old, case)
                elif case == 'pending':
                    with _database(actions) as db:
                        with db:db.execute("UPDATE actions SET state='pending'")
                with self.assertRaises(recovery.RecoveryError):
                    recovery.plan_retirement(config, [ref], AUTHORIZATION)

    def test_changed_plan_or_failed_transaction_grants_no_new_rights(self):
        config, store, actions = self.profile('changed')
        _, ref = self.held(store, actions)
        plan = recovery.plan_retirement(config, [ref], AUTHORIZATION)
        self.message(store, 'arrived-after-plan')
        with self.assertRaises(recovery.RecoveryError):recovery.apply_retirement(config, plan, QUIESCENCE)
        plan = recovery.plan_retirement(config, [ref], AUTHORIZATION)
        before = self.original_rows(actions)
        with patch.object(recovery, '_mac', side_effect=ValueError('Synthetic interruption')):
            with self.assertRaises(recovery.RecoveryError):recovery.apply_retirement(config, plan, QUIESCENCE)
        self.assertEqual(self.original_rows(actions), before)
        current = self.message(store, 'after-interruption')
        self.assertTrue(execution.inspect_context(actions, current, 'owner')['read_only'])

    def test_rolled_back_retirement_retains_backups_and_same_operation_can_retry(self):
        config, store, actions = self.profile('retry-after-rollback')
        _, ref = self.held(store, actions)
        plan = recovery.plan_retirement(config, [ref], AUTHORIZATION)
        before = self.original_rows(actions)
        with patch.object(recovery, '_mac', side_effect=ValueError('Synthetic interruption')):
            with self.assertRaises(recovery.RecoveryError):
                recovery.apply_retirement(config, plan, QUIESCENCE)
        directory = config.parent / 'execution-recovery-backups' / plan['operation']
        failed = {item: item.read_bytes() for item in directory.glob('attempt-*/*.sqlite3')}
        self.assertEqual(len(failed), 2)
        result = recovery.apply_retirement(config, plan, QUIESCENCE)
        self.assertEqual(result['status'], 'retired_unknown')
        self.assertEqual(result['operation'], plan['operation'])
        self.assertEqual(result['ingestion_boundary'], plan['ingestion_boundary'])
        self.assertEqual(self.original_rows(actions), before)
        self.assertEqual(len(list(directory.iterdir())), 2)
        self.assertTrue(all(item.read_bytes() == contents for item, contents in failed.items()))
        self.assertFalse(execution.inspect_context(actions, self.message(store, 'fresh'), 'owner')['read_only'])

    def test_retired_records_and_original_attempts_have_sql_fences(self):
        config, store, actions = self.profile('fences')
        _, ref = self.held(store, actions)
        self.retire(config, [ref])
        commands = [('DELETE FROM attempts WHERE request=?', (ref,)),
                    ('DELETE FROM actions WHERE request=?', (ref,)),
                    ('UPDATE actions SET updated=0 WHERE request=?', (ref,)),
                    ('UPDATE attempts SET created=0 WHERE request=?', (ref,)),
                    ('DELETE FROM execution_retirements WHERE request_ref=?', (ref,)),
                    ('INSERT INTO attempts(request,created,mode) VALUES (?,0,\'native\')', (ref,)),
                    ('INSERT INTO actions(request,ordinal,kind,state,metadata,updated) VALUES (?,2,\'native\',\'pending\',\'{}\',0)', (ref,))]
        for command, parameters in commands:
            with self.subTest(command=command), closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
                with self.assertRaises(sqlite3.IntegrityError):db.execute(command, parameters)

    def test_private_backup_cannot_follow_a_redirected_directory(self):
        config, store, actions = self.profile('backup-boundary')
        _, ref = self.held(store, actions)
        plan = recovery.plan_retirement(config, [ref], AUTHORIZATION)
        outside = self.root / 'outside';outside.mkdir()
        (config.parent / 'execution-recovery-backups').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(recovery.RecoveryError):recovery.apply_retirement(config, plan, QUIESCENCE)
        self.assertEqual(list(outside.iterdir()), [])
        current = self.message(store, 'new-after-refusal')
        self.assertTrue(execution.inspect_context(actions, current, 'owner')['read_only'])

    def test_forged_witness_does_not_admit_a_fresh_request(self):
        config, store, actions = self.profile('forged-witness')
        _, ref = self.held(store, actions)
        self.retire(config, [ref])
        self.corrupt_record(actions, lambda value: value.update(authorization_ref='f' * 64))
        current = self.message(store, 'fresh-after-forgery')
        self.assertTrue(execution.inspect_context(actions, current, 'owner')['read_only'])

    def test_recovery_is_not_an_ai_tool_and_old_request_cannot_restore_completion(self):
        from teams_assistant.capabilities import ALL_TOOLS
        from teams_assistant.native_agent import load_native_completion
        config, store, actions = self.profile('not-a-tool')
        old, ref = self.held(store, actions)
        self.retire(config, [ref])
        self.assertFalse(any('retire' in name or 'recovery' in name for name in ALL_TOOLS))
        retained = load_native_completion(actions, old)
        self.assertTrue(retained[2]['held'])
        self.assertFalse(retained[2]['restored'])
        self.assertEqual(retained[2]['verification']['status'], 'blocked')

    def test_explicit_operator_work_item_is_fresh_local_only_and_idempotent(self):
        config, store, actions = self.profile('operator-work')
        _, ref = self.held(store, actions)
        plan = self.retire(config, [ref])
        before = store.counts()
        question = 'Perform a new independent staging verification using fresh test data; do not replay historical effects.'
        work = recovery.create_verification_request(config, plan['operation'], question)
        self.assertFalse(work['teams_send_queued'])
        self.assertTrue(work['execution_admitted'])
        saved = store.get(work['request_key'])
        self.assertEqual(saved['state'], 'draft')
        self.assertIsNone(saved['response_id'])
        self.assertEqual(store.counts().get('queued', 0), before.get('queued', 0))
        same = recovery.create_verification_request(config, plan['operation'], question)
        self.assertEqual(same, work)
        with self.assertRaises(recovery.RecoveryError):
            recovery.create_verification_request(config, plan['operation'], 'Change the task after it was authorized.')

    def test_operator_work_failure_never_leaves_a_queued_historical_resend(self):
        config, store, actions = self.profile('operator-rollback')
        _, ref = self.held(store, actions)
        plan = self.retire(config, [ref])
        with store.db:
            store.db.execute("CREATE TRIGGER refuse_operator_marker BEFORE INSERT ON metadata "
                "WHEN NEW.key LIKE 'operator-verification:%' BEGIN SELECT RAISE(ABORT,'fixture'); END")
        before = store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0]
        with self.assertRaises(recovery.RecoveryError):
            recovery.create_verification_request(config, plan['operation'], 'Perform a new isolated verification.')
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], before)
        self.assertEqual(store.counts().get('queued', 0), 0)


if __name__ == '__main__':
    unittest.main()
