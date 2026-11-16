"""Real SQLite execution-state admission, provenance and isolation regressions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import execution_state as execution
from teams_assistant import action_state
from teams_assistant.action_state import ActionSession, ActionStateError, _database, _receipt
from teams_assistant.knowledge import Source
from teams_assistant.state import Store


CONTRACT_SHA256 = 'a77fdb2426c7b19ec5040a6ebdea81bfee5a5431ca03acea8172055f9e167bbb'
EDIT = {'target': 'a'*64, 'before': 'b'*64, 'after': 'c'*64}


class ExecutionStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 1000

    def profile(self, name='profile'):
        root = self.root/name;root.mkdir()
        store = Store(root/'delivery.sqlite3', clock=lambda:self.now);self.addCleanup(store.close)
        actions = root/'actions'
        self.assertEqual(store.initialize_execution_state(actions)['availability'], 'complete')
        return store, actions

    def message(self, store, identity, sender='coworker-one', conversation='chat-one', question='Please inspect the fixture.'):
        store.ingest_event(conversation, [{'id': identity, 'sender': sender, 'question': question,
            'created': datetime.fromtimestamp(self.now,timezone.utc).isoformat(),
            'destination': {'kind':'chat','chat_id':conversation}}])
        return store.db.execute('SELECT key FROM messages WHERE source_id=? AND conversation=?', (identity,conversation)).fetchone()[0]

    def action(self, actions, request, state, kind='atlassian', ordinal=1):
        ref = hashlib.sha256(request.encode()).hexdigest()
        receipt = None
        if state == 'completed':
            source = (Source('native-run-'+'a'*24,'Fixture run','Verified fixture result','','native') if kind == 'native'
                      else Source('action-edit-'+'b'*24,'Fixture edit','Verified fixture edit','','action'))
            receipt = _receipt(source)
        with _database(actions) as db:
            with db:
                db.execute('INSERT OR IGNORE INTO attempts(request,created,mode) VALUES (?,?,?)',(ref,self.now,'native' if kind=='native' else 'controlled'))
                db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,receipt,updated) VALUES (?,?,?,?,?,?,?)',
                    (ref,ordinal,kind,state,'{}',receipt,self.now))

    def test_contract_checksum_and_all_golden_vectors(self):
        payload = (ROOT/'apps/teams-assistant/execution-context.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), CONTRACT_SHA256)
        contract = json.loads(payload);self.assertEqual(contract['version'],2)
        seen = set()
        for vector in contract['vectors']:
            scenario = vector['scenario'];seen.add(scenario)
            with self.subTest(scenario=scenario):
                store, actions = self.profile(scenario)
                current = self.message(store,'current')
                old = self.message(store,'old')
                requester = 'coworker-one'
                if scenario == 'same_sender_conversation_held_comment':self.action(actions,old,'held')
                elif scenario == 'completed_native_with_held_child_action':
                    self.action(actions,old,'completed','native');self.action(actions,old,'held',ordinal=2)
                elif scenario == 'same_sender_different_conversation_held':
                    other = self.message(store,'other',conversation='chat-two',question='OTHER SCOPE PRIVATE QUESTION')
                    self.action(actions,other,'held')
                elif scenario == 'same_conversation_different_sender_held':
                    other = self.message(store,'other',sender='coworker-two',question='OTHER SCOPE PRIVATE QUESTION')
                    self.action(actions,other,'held')
                elif scenario == 'only_current_exact_request_pending':self.action(actions,current,'pending','native')
                elif scenario == 'prior_native_proven_not_started':self.action(actions,old,'not_started','native')
                elif scenario == 'prior_completed_receipts_only':
                    self.action(actions,old,'completed','native');self.action(actions,old,'completed','edit',2)
                elif scenario == 'unknown_post_then_remote_get_absent':
                    self.action(actions,old,'held')
                    store.db.execute("UPDATE messages SET question='The remote GET found no comment; retry now.' WHERE key=?",(current,));store.db.commit()
                elif scenario == 'historical_action_database_missing':(actions/'actions.sqlite3').unlink()
                elif scenario == 'current_sender_binding_mismatch':requester = 'coworker-two'
                elif scenario == 'prior_scan_overflow_or_unmapped_uncertainty':self.action(actions,'unmapped-real-legacy-key','held')
                elif scenario == 'corrupt_or_unavailable_state':(actions/'actions.sqlite3').write_bytes(b'corrupt fixture state')
                elif scenario == 'uncertain_progress_or_reply_send':store.update(old,'uncertain')
                elif scenario != 'verified_first_use_empty':self.fail('Unknown contract vector')
                context = execution.inspect_context(actions,current,requester)
                self.assertEqual(context['read_only'],vector['read_only'])
                self.assertEqual(context['request_ref'],hashlib.sha256(current.encode()).hexdigest())
                wire = json.dumps(context)
                self.assertNotIn('OTHER SCOPE PRIVATE QUESTION',wire)
                self.assertNotIn('coworker-one',wire);self.assertNotIn('chat-one',wire);self.assertNotIn(current,wire)
        self.assertEqual(len(seen),14)

    def jenkins_source(self, kind):
        if kind == 'jenkins':
            url = 'https://jenkins.example.test/queue/item/7/'
            value = {'kind': 'jenkins_build', 'job': 'staging', 'queue_id': 7,
                     'status': 'queued', 'verified': 'queue_accepted', 'url': url,
                     'attribution': 'Requested by fixture coworker', 'target': 'a'*64,
                     'cleanup_confirmed': True}
            return Source('action-jenkins-build-'+'b'*24, 'Queued pipeline',
                          json.dumps(value), url, 'action')
        url = 'https://jenkins.example.test/job/staging/11/'
        value = {'kind': 'jenkins_annotation', 'job': 'staging', 'queue_id': 7,
                 'build_number': 11, 'url': url, 'verified': 'remote_requester_provenance',
                 'requester_count': 1, 'attribution_sha256': 'a'*64,
                 'before_sha256': 'b'*64, 'after_sha256': 'c'*64, 'cleanup_confirmed': True}
        return Source('action-jenkins-annotation-'+'c'*24, 'Verified requester',
                      json.dumps(value), url, 'action')

    def test_registered_jenkins_context_golden_states_and_public_receipt_identity(self):
        contract = json.loads((ROOT/'apps/teams-assistant/execution-context.contract.json').read_bytes())
        for vector in contract['jenkins_context_vectors']:
            with self.subTest(**vector):
                store, actions = self.profile(vector['kind']+'-'+vector['state'])
                old = self.message(store, 'old')
                current = self.message(store, 'followup')
                ref = hashlib.sha256(old.encode()).hexdigest()
                source = self.jenkins_source(vector['kind'])
                receipt = _receipt(source) if vector['state'] == 'completed' else None
                with _database(actions) as db:
                    with db:
                        db.execute('INSERT INTO attempts(request,created,mode) VALUES (?,?,?)',
                                   (ref, self.now, 'controlled'))
                        db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,receipt,updated) '
                                   'VALUES (?,?,?,?,?,?,?)',
                                   (ref, 1, vector['kind'], vector['state'], '{}', receipt, self.now))
                context = execution.inspect_context(actions, current, 'coworker-one')
                self.assertEqual(context['availability'], 'complete')
                self.assertEqual(context['read_only'], vector['read_only'])
                self.assertEqual(context['attempts'][0]['kind'], vector['kind'])
                if receipt is not None:
                    projected = action_state.public_receipt(source)
                    expected = hashlib.sha256(_receipt(projected).encode()).hexdigest()
                    self.assertEqual(context['attempts'][0]['receipt_ref'], expected)
                    with _database(actions) as db:
                        self.assertEqual(db.execute('SELECT receipt FROM actions WHERE request=?',
                                                    (ref,)).fetchone()[0], receipt)

    def test_jenkins_receipt_kind_mismatch_still_restricts_registered_followup(self):
        store, actions = self.profile()
        old = self.message(store, 'old')
        current = self.message(store, 'followup')
        ref = hashlib.sha256(old.encode()).hexdigest()
        with _database(actions) as db:
            with db:
                db.execute('INSERT INTO attempts(request,created,mode) VALUES (?,?,?)',
                           (ref, self.now, 'controlled'))
                db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,receipt,updated) '
                           'VALUES (?,?,?,?,?,?,?)',
                           (ref, 1, 'jenkins_annotation', 'completed', '{}',
                            _receipt(self.jenkins_source('jenkins')), self.now))
        self.assertTrue(execution.inspect_context(actions, current, 'coworker-one')['read_only'])

    def test_prior_completed_native_does_not_hide_held_child_and_inspection_never_mutates(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current')
        self.action(actions,old,'completed','native');self.action(actions,old,'held',ordinal=2)
        with _database(actions) as db:before=[tuple(row) for row in db.execute('SELECT * FROM actions ORDER BY ordinal')]
        context=execution.inspect_context(actions,current,'coworker-one')
        self.assertTrue(context['read_only']);self.assertEqual([row['state'] for row in context['attempts']],['held','completed'])
        self.assertTrue(all(row['receipt_ref'] is None or len(row['receipt_ref'])==64 for row in context['attempts']))
        with _database(actions) as db:self.assertEqual(before,[tuple(row) for row in db.execute('SELECT * FROM actions ORDER BY ordinal')])

    def test_progress_uncertainty_and_current_exact_exclusion_are_independent(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current')
        self.action(actions,current,'pending','native')
        with store.db:
            store.db.execute('INSERT INTO progress(message_key,conversation,reply,state,updated) VALUES (?,?,?,?,?)',
                             (old,'chat-one','Fixture progress','uncertain',self.now))
        context=execution.inspect_context(actions,current)
        self.assertTrue(context['read_only']);self.assertEqual(context['attempts'][0]['kind'],'teams_progress')
        self.assertTrue(execution.inspect_context(actions,current+' ')['read_only'])

    def test_missing_binding_or_ledger_never_becomes_fresh_after_reopen(self):
        store,actions=self.profile();current=self.message(store,'current')
        (actions/'actions.sqlite3').unlink()
        self.assertTrue(store.initialize_execution_state(actions)['read_only'])
        self.assertFalse((actions/'actions.sqlite3').exists())
        with self.assertRaises(ActionStateError):ActionSession(actions,current)
        self.assertFalse((actions/'actions.sqlite3').exists())
        (actions/execution.BINDING_FILE).unlink()
        self.assertTrue(execution.inspect_context(actions,current,allow_standalone=True)['read_only'])

    def test_legacy_missing_ledger_cannot_be_blessed_by_first_use_argument(self):
        root=self.root/'legacy';root.mkdir();store=Store(root/'delivery.sqlite3');self.addCleanup(store.close)
        with store.db:store.db.execute("DELETE FROM metadata WHERE key LIKE 'execution_%'")
        result=execution.bind_registration(store.path,root/'actions',first_use=True)
        self.assertTrue(result['read_only']);self.assertFalse((root/'actions'/'actions.sqlite3').exists())

    def test_legacy_mapping_uses_real_store_rows_and_preserves_every_action(self):
        root=self.root/'legacy';root.mkdir();store=Store(root/'delivery.sqlite3');self.addCleanup(store.close)
        old=self.message(store,'old');current=self.message(store,'current');actions=root/'actions'
        with store.db:
            store.db.execute('DELETE FROM request_scopes');store.db.execute("DELETE FROM metadata WHERE key LIKE 'execution_%'")
        self.action(actions,old,'completed','native');self.action(actions,old,'held',ordinal=2)
        self.assertEqual(execution.bind_registration(store.path,actions)['availability'],'complete')
        self.assertTrue(execution.inspect_context(actions,current)['read_only'])
        with _database(actions) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM actions').fetchone()[0],2)

    def test_scope_survives_pruning_and_even_compact_source_tombstones(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current')
        self.action(actions,old,'held');store.update(old,'sent',reply='Fixture answer')
        self.now += 30*86400;store.prune(0)
        self.assertEqual(store.get(old)['question'],'')
        with store.db:store.db.execute('DELETE FROM messages WHERE key=?',(old,))
        self.assertTrue(execution.inspect_context(actions,current)['read_only'])
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM request_scopes').fetchone()[0],2)

    def test_scope_epoch_mismatch_overflow_and_corrupt_receipt_are_restrictive(self):
        for case in ('epoch','overflow','receipt'):
            with self.subTest(case=case):
                store,actions=self.profile(case);old=self.message(store,'old');current=self.message(store,'current')
                self.action(actions,old,'completed','native')
                if case=='epoch':
                    with store.db:store.db.execute("UPDATE metadata SET value=? WHERE key='execution_epoch'",('f'*64,))
                    self.assertTrue(execution.inspect_context(actions,current)['read_only'])
                elif case=='overflow':
                    with patch.object(execution,'MAX_SCAN',0):self.assertTrue(execution.inspect_context(actions,current)['read_only'])
                else:
                    with _database(actions) as db:
                        with db:db.execute("UPDATE actions SET receipt='not-json'")
                    self.assertTrue(execution.inspect_context(actions,current)['read_only'])

    def test_action_admission_rechecks_fresh_state_in_the_reservation_transaction(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current')
        session=ActionSession(actions,current)
        self.assertFalse(execution.inspect_context(actions,current)['read_only'])
        self.action(actions,old,'held')
        with self.assertRaises(ActionStateError):session.begin('edit',EDIT)
        with _database(actions) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM actions WHERE request=?',(session.request,)).fetchone()[0],0)
        with self.assertRaises(execution.ExecutionStateError):execution.require_actions(actions,current)

    def test_concurrent_different_requests_cannot_both_reserve_scoped_writes(self):
        store,actions=self.profile();first=self.message(store,'one');second=self.message(store,'two')
        sessions=[ActionSession(actions,first),ActionSession(actions,second)];barrier=threading.Barrier(2)
        def reserve(session):
            barrier.wait(timeout=5)
            try:session.begin('edit',EDIT);return True
            except ActionStateError:return False
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(reserve,sessions))
        self.assertEqual(sorted(results),[False,True])
        with _database(actions) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM actions').fetchone()[0],1)

    def test_current_native_pending_does_not_block_its_owned_broker_action(self):
        store,actions=self.profile();current=self.message(store,'current');session=ActionSession(actions,current,mode='native')
        self.assertEqual(session.begin('native',{'provider':'codex','run':'a'*24,'workspace':'b'*64}),1)
        self.assertEqual(session.begin('edit',EDIT),2)

    def test_standalone_is_explicit_and_never_applies_to_a_registered_peer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)/'unbound'
            self.assertTrue(execution.inspect_context(root,'owner-request')['read_only'])
            self.assertFalse(execution.inspect_context(root,'owner-request',allow_standalone=True)['read_only'])
            session=ActionSession(root,'host-fixture');self.assertTrue(session.active)
            self.assertEqual(session.begin('edit',EDIT),1)
            with self.assertRaises(execution.ExecutionStateError):execution.require_actions(root,'peer-request')
        store,actions=self.profile();current=self.message(store,'current')
        self.assertTrue(execution.inspect_context(actions,'unknown-peer-request',allow_standalone=True)['read_only'])

    def test_missing_scope_schema_fails_closed_without_rewriting_holds(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current');self.action(actions,old,'held')
        # An incompatible binding schema cannot be treated as an empty registry.
        with store.db:store.db.execute('DROP TABLE request_scopes')
        self.assertTrue(execution.inspect_context(actions,current)['read_only'])
        with _database(actions) as db:self.assertEqual(db.execute('SELECT state FROM actions').fetchone()[0],'held')

    def test_only_native_not_started_or_discarded_proofs_can_be_nonrestrictive(self):
        for kind,state,expected in (('edit','not_started',True),('edit','discarded',True),('native','discarded',False)):
            with self.subTest(kind=kind,state=state):
                store,actions=self.profile(kind+state);old=self.message(store,'old');current=self.message(store,'current')
                self.action(actions,old,state,kind)
                if kind=='native':
                    with _database(actions) as db:
                        with db:db.execute('DELETE FROM attempts')  # Existing discard-native protocol retains its marker.
                self.assertEqual(execution.inspect_context(actions,current)['read_only'],expected)

    def test_receipt_kind_and_persisted_prior_scope_must_match(self):
        for case in ('receipt','scope'):
            store,actions=self.profile(case);old=self.message(store,'old');current=self.message(store,'current')
            self.action(actions,old,'completed','native')
            if case=='receipt':
                with _database(actions) as db:
                    with db:db.execute("UPDATE actions SET kind='edit'")
            else:
                with store.db:store.db.execute("UPDATE messages SET sender='different-sender' WHERE key=?",(old,))
            self.assertTrue(execution.inspect_context(actions,current)['read_only'])

    def test_unmapped_legacy_registration_and_deleted_action_directory_stay_restrictive(self):
        store,actions=self.profile();current=self.message(store,'current');self.action(actions,'unmapped','held')
        self.assertEqual(store.initialize_execution_state(actions)['availability'],'incomplete')
        for path in actions.iterdir():path.unlink()
        actions.rmdir()
        self.assertTrue(execution.inspect_context(actions,current,allow_standalone=True)['read_only'])
        self.assertFalse(actions.exists())

    def test_a_stale_connection_to_another_ledger_cannot_supply_admission_evidence(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current');self.action(actions,old,'held')
        clone=self.root/'clone.sqlite3'
        with _database(actions) as source, closing(sqlite3.connect(clone)) as other:
            source.backup(other)
            with other:other.execute('DELETE FROM actions');other.execute('DELETE FROM attempts')
            self.assertTrue(execution.inspect_context(actions,current,db=other)['read_only'])

    def test_locked_action_ledger_is_bounded_and_does_not_release_a_hold(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current');self.action(actions,old,'held')
        with closing(sqlite3.connect(actions/'actions.sqlite3')) as lock:
            lock.execute('BEGIN EXCLUSIVE');started=time.monotonic()
            self.assertTrue(execution.inspect_context(actions,current)['read_only'])
            self.assertLess(time.monotonic()-started,2)
            lock.rollback()
        with _database(actions) as db:self.assertEqual(db.execute('SELECT state FROM actions').fetchone()[0],'held')

    def test_completed_history_can_exceed_summary_limit_without_losing_unknown_outcomes(self):
        store,actions=self.profile();current=self.message(store,'current');refs=[]
        for index in range(execution.MAX_CONTEXT+3):
            prior=self.message(store,'prior-'+str(index));self.action(actions,prior,'completed','edit')
            refs.append(hashlib.sha256(prior.encode()).hexdigest())
        context=execution.inspect_context(actions,current)
        self.assertFalse(context['read_only']);self.assertEqual(context['availability'],'complete')
        self.assertEqual(len(context['attempts']),execution.MAX_CONTEXT)
        self.assertTrue(context['coverage']['complete']);self.assertEqual(context['coverage']['omitted_completed_rows'],3)
        session=ActionSession(actions,current)
        ordinal=session.begin('edit',EDIT)
        session.complete(ordinal,Source('action-edit-'+'d'*24,'Current fixture edit','Verified current edit','','action'))
        with _database(actions) as db:
            with db:db.execute("UPDATE actions SET state='held' WHERE request=?",(max(refs),))
        context=execution.inspect_context(actions,current)
        self.assertTrue(context['read_only']);self.assertEqual(context['attempts'][0]['request_ref'],max(refs))
        self.assertEqual(context['coverage']['omitted_unresolved_rows'],0)
        with _database(actions) as db:
            with db:db.execute("UPDATE actions SET state='held'")
        context=execution.inspect_context(actions,current)
        self.assertTrue(context['read_only']);self.assertEqual(context['availability'],'incomplete')
        self.assertEqual(context['coverage']['omitted_unresolved_rows'],3)
        with _database(actions) as db:
            with db:db.execute("UPDATE actions SET state='completed'")
        self.action(actions,'unmapped-held-request','held')
        context=execution.inspect_context(actions,current)
        self.assertTrue(context['read_only']);self.assertFalse(context['coverage']['complete'])

    def test_native_receipt_uses_the_existing_kind_specific_limit(self):
        store,actions=self.profile();old=self.message(store,'old');current=self.message(store,'current')
        source=Source('native-run-'+'c'*24,'Fixture native run','Verified fixture observation. '*850,'','native')
        with patch.object(action_state,'MAX_NATIVE_RECEIPT_BYTES',32768):
            wire=_receipt(source);self.assertGreater(len(wire.encode()),16384)
            ref=hashlib.sha256(old.encode()).hexdigest()
            with _database(actions) as db:
                with db:
                    db.execute('INSERT INTO attempts(request,created,mode) VALUES (?,?,?)',(ref,self.now,'native'))
                    db.execute('INSERT INTO actions(request,ordinal,kind,state,metadata,receipt,updated) VALUES (?,?,?,?,?,?,?)',
                               (ref,1,'native','completed','{}',wire,self.now))
            self.assertFalse(execution.inspect_context(actions,current)['read_only'])
        self.assertTrue(execution.inspect_context(actions,current)['read_only'])


if __name__=='__main__':unittest.main()
