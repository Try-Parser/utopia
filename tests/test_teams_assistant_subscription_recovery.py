"""Offline callback rotation and witnessed fresh-attempt recovery regressions."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import test_teams_assistant_webhooks as fixtures
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import webhooks
from teams_assistant.graph import ApiError
from teams_assistant.subscription_recovery import may_create_fresh

BAD='/chats/bad/messages'
NEW='https://next.example/teams/notifications'


class ObservedGraph(fixtures.FakeGraph):
    def __init__(self,test):
        super().__init__();self.test=test;self.owner=fixtures.USER;self.guest=False
        self.chat_rows=[{'id':'bad','chatType':'oneOnOne'},{'id':'good','chatType':'group'}]
        self.on_list=None;self.advance=True
    def me(self):
        self.calls.append(('me',))
        return {'id':self.owner,'userType':'Guest' if self.guest else 'Member'}
    def subscriptions(self):
        rows=deepcopy(super().subscriptions())
        if self.advance:self.test.now+=0.01
        if self.on_list:self.on_list(self)
        return rows
    def get_chat(self,identity):
        self.calls.append(('get_chat',identity))
        return next((dict(row) for row in self.chat_rows if row['id']==identity),{})


class SubscriptionRecoveryTests(unittest.TestCase):
    runtime=fixtures.WebhookTests.runtime
    relay_factory=fixtures.WebhookTests.relay_factory
    def setUp(self):
        fixtures.WebhookTests.setUp(self)
        self.graph=ObservedGraph(self)
    def seed(self):
        self.graph.create_errors[BAD]=ApiError('Synthetic lost response',uncertain=True)
        runtime=self.runtime();runtime._setup();runtime._bind_callback()
        runtime._record_discovery(runtime._desired())
        for resource in [r[0] for r in self.rows(runtime)]:runtime._maintain(resource)
        self.original=self.row(runtime)
        self.graph.create_errors.clear()
        return runtime
    def rows(self,runtime):
        with runtime._db() as db:return [tuple(row) for row in db.execute('SELECT resource,state FROM subscriptions')]
    def row(self,runtime):
        with runtime._db() as db:return dict(db.execute('SELECT * FROM subscriptions WHERE resource=?',(BAD,)).fetchone())
    def witnesses(self,runtime):
        with runtime._db() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT value FROM metadata WHERE key LIKE 'subscription-recovery:%'")]
    def creates(self):return [call for call in self.graph.calls if call[0]=='create' and call[1]==BAD]
    def start(self):
        runtime=self.runtime(relay_factory=self.relay_factory())
        try:runtime.__enter__()
        except (ApiError,ValueError):self.fail('An unresolved resource aborted the protected receiver startup')
        self.addCleanup(runtime.__exit__)
        return runtime
    def reconnect(self):
        self.config['webhook'].update(mode='automatic',public_url='')
        return self.start()

    def test_policy_versioned_golden_vectors_and_checksum(self):
        raw=(ROOT/'apps/teams-assistant/subscription-recovery.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'9f2f265e02a2224f29d1ddc2acac0a33dea79839bba97645fcfb3d0ce1140305')
        contract=json.loads(raw)
        for vector in contract['vectors']:
            with self.subTest(vector=vector['id']):
                case=deepcopy(contract['base']);case.update(vector.get('replace',{}))
                case['row'].update(vector.get('row',{}))
                if 'observation' in vector:case['observations'][0].update(vector['observation'])
                if 'observation_count' in vector:case['observations']=case['observations'][:vector['observation_count']]
                self.assertIs(may_create_fresh(**case),vector['allowed'])

    def test_bootstrap_isolates_unknown_and_restores_unrelated_owned_watches(self):
        self.seed();runtime=self.reconnect();runtime.step()
        self.assertTrue(runtime.server);self.assertFalse(self.relay_instance.closed)
        self.assertEqual(len(self.creates()),1)
        current=self.row(runtime)
        for key in ('id','secret','expires','attempted','state'):self.assertEqual(current[key],self.original[key])
        self.assertEqual(runtime._pending_callbacks()[BAD],{'url':fixtures.CALLBACK,'state':'uncertain'})
        self.assertTrue(all(r['notificationUrl']==runtime.settings['public_url'] for r in self.graph.remote))
        self.assertTrue(any(call==('resync_chat','good') for call in self.assistant.calls))
        self.assertFalse(any(call==('resync_chat','bad') for call in self.assistant.calls))
        self.assertTrue(runtime.status()['receiver_ready']);self.assertEqual(runtime.status()['pending_callback_rotations'],1)
        self.assertEqual(runtime.status()['state'],'failed')

    def test_stale_unknown_rotates_and_creates_only_after_durable_witness(self):
        self.seed();runtime=self.reconnect();self.now+=601
        observed=[];original=self.graph.create_subscription
        def create(*args):
            if args[0]==BAD:
                observed.extend(self.witnesses(runtime));self.assertEqual(self.row(runtime)['state'],'creating')
            return original(*args)
        with patch.object(self.graph,'create_subscription',side_effect=create):self.assertTrue(runtime._maintain(BAD))
        self.assertEqual(len(self.creates()),2);self.assertEqual(len(observed),1)
        self.assertEqual(observed[0]['previous_outcome'],'unknown')
        self.assertEqual(observed[0]['row']['attempted'],self.original['attempted'])
        self.assertEqual(observed[0]['old_callback'],fixtures.CALLBACK)
        self.assertEqual(self.row(runtime)['state'],'active');self.assertNotIn(BAD,runtime._pending_callbacks())
        self.assertNotEqual(self.row(runtime)['secret'],self.original['secret'])
        runtime.step();self.assertIn(('resync_chat','bad'),self.assistant.calls)
        runtime._maintain(BAD);self.assertEqual(len(self.creates()),2)

    def test_normal_maintenance_also_recovers_eligible_unknown_without_callback_change(self):
        runtime=self.seed();self.now+=601
        self.assertTrue(runtime._maintain(BAD));self.assertEqual(len(self.creates()),2)
        self.assertEqual(len(self.witnesses(runtime)),1)

    def test_two_new_unknown_attempts_have_separate_waits_and_retained_witnesses(self):
        runtime=self.seed();self.now+=601
        self.graph.create_errors[BAD]=ApiError('Second lost response',uncertain=True)
        self.assertFalse(runtime._maintain(BAD));self.assertEqual(len(self.creates()),2)
        self.assertEqual(len(self.witnesses(runtime)),1)
        runtime._maintain(BAD);self.assertEqual(len(self.creates()),2)
        self.now+=601;self.graph.create_errors.clear()
        self.assertTrue(runtime._maintain(BAD));self.assertEqual(len(self.creates()),3)
        witnesses=self.witnesses(runtime);self.assertEqual(len(witnesses),2)
        self.assertEqual({w['previous_outcome'] for w in witnesses},{'unknown'})
        self.assertNotEqual(witnesses[0]['row']['attempted'],witnesses[1]['row']['attempted'])

    def test_crash_before_release_commit_rolls_back_witness_and_row(self):
        runtime=self.seed();self.now+=601;before=self.row(runtime)
        with patch.object(webhooks.secrets,'token_urlsafe',side_effect=RuntimeError('Synthetic crash')):
            with self.assertRaises(RuntimeError):runtime._release_unknown(before,fixtures.CALLBACK)
        self.assertEqual(self.row(runtime),before);self.assertEqual(self.witnesses(runtime),[])
        self.assertEqual(len(self.creates()),1)

    def test_crash_after_release_before_create_resumes_one_normal_create(self):
        runtime=self.seed();self.now+=601
        self.assertTrue(runtime._release_unknown(self.row(runtime),fixtures.CALLBACK))
        self.assertEqual(self.row(runtime)['state'],'new');self.assertEqual(len(self.creates()),1)
        runtime=self.runtime();runtime._setup();runtime._bind_callback();runtime._maintain(BAD);runtime._maintain(BAD)
        self.assertEqual(len(self.creates()),2);self.assertEqual(len(self.witnesses(runtime)),1)

    def test_failed_exact_cas_rolls_back_witness_and_leaves_unknown_untouched(self):
        runtime=self.seed();self.now+=601;before=self.row(runtime)
        with runtime._db() as db:
            db.execute("""CREATE TRIGGER refuse_release BEFORE UPDATE OF state ON subscriptions
                WHEN OLD.resource='/chats/bad/messages' AND NEW.state='new'
                BEGIN SELECT RAISE(IGNORE); END""")
        with self.assertRaisesRegex(ValueError,'row changed'):
            runtime._release_unknown(before,fixtures.CALLBACK)
        self.assertEqual(self.row(runtime),before);self.assertEqual(self.witnesses(runtime),[])
        self.assertEqual(len(self.creates()),1)

    def test_rotation_crash_keeps_original_callbacks_and_resumes_without_duplicate_create(self):
        runtime=self.seed();runtime.settings['public_url']=NEW
        with patch.object(runtime,'_save_pending_callbacks',side_effect=RuntimeError('Synthetic rotation crash')):
            with self.assertRaises(RuntimeError):runtime._bind_callback()
        self.assertEqual(runtime._pending_callbacks()[BAD],{'url':fixtures.CALLBACK,'state':'uncertain'})
        self.config['webhook']['public_url']=NEW
        with self.runtime() as resumed:
            resumed.step()
            self.assertEqual(len(self.creates()),1)
            self.assertEqual(resumed._pending_callbacks()[BAD]['url'],fixtures.CALLBACK)
            healthy=[call for call in self.graph.calls if call[0]=='create' and call[1]=='/chats/good/messages']
            self.assertEqual(len(healthy),2)
            self.assertTrue(all(row['notificationUrl']==NEW for row in self.graph.remote))

    def test_recovered_chat_uses_actual_engine_monitoring_and_durable_delivery_dedup(self):
        import test_teams_assistant_engine as engine_fixtures
        from teams_assistant.engine import Assistant, timestamp
        from teams_assistant.state import Store
        class DeliveryGraph(ObservedGraph):
            def __init__(self,test):super().__init__(test);self.incoming=[];self.quoted=[]
            def members(self,identity):
                return [{'userId':user,'tenantId':fixtures.TENANT} for user in (fixtures.USER,'colleague')]
            def messages(self,identity,since=None):
                return [message for message in self.incoming if identity=='bad' and
                        (since is None or timestamp(message['createdDateTime'])>timestamp(since))]
            def send_chat_reply(self,identity,source_id,reply):
                self.quoted.append((identity,source_id,reply));return {'id':'reply-'+str(len(self.quoted))}
        self.graph=DeliveryGraph(self)
        self.config.update(send_mode='auto',pause_on_manual_reply=False)
        store=Store(Path(self.temporary.name)/'delivery.sqlite3',clock=lambda:self.now)
        self.addCleanup(store.close)
        self.assistant=Assistant(self.config,self.graph,engine_fixtures.FakeKnowledge(),
                                 engine_fixtures.FakeAI(),store,clock=lambda:self.now)
        self.assistant.initialize()
        self.graph.incoming=[engine_fixtures.message('before-monitoring',when=self.now-10000),
                             engine_fixtures.message('current-question',when=self.now+1)]
        self.seed();self.now+=601
        with self.runtime() as runtime:
            runtime.step();self.assistant.process();self.assertEqual(store.counts(),{'sent':1})
            runtime._resync_resource(BAD);self.assistant.process()
            self.assertEqual(store.counts(),{'sent':1});self.assertEqual(len(self.graph.quoted),1)
            self.assertEqual(self.graph.quoted[0][1],'current-question')
            self.assertEqual(self.row(runtime)['state'],'active')

    def test_changed_row_binding_callback_config_or_late_proof_cannot_release(self):
        for change in ('row','binding','pending','config','late'):
            with self.subTest(change=change):
                # Each case has its own isolated private store and original attempt.
                with self.subTest():
                    self.setUp();runtime=self.seed();self.now+=601;called=[]
                    def race(graph):
                        if called:return
                        called.append(True)
                        if change=='row':
                            with runtime._db() as db:db.execute('UPDATE subscriptions SET secret=? WHERE resource=?',('r'*48,BAD))
                        elif change=='binding':
                            with runtime._db() as db:db.execute("UPDATE metadata SET value=? WHERE key='binding'",(json.dumps([fixtures.TENANT,fixtures.USER,fixtures.CLIENT,NEW]),))
                        elif change=='pending':runtime._save_pending_callbacks({BAD:{'url':NEW,'state':'uncertain'}})
                        elif change=='config':self.config['client_id']=fixtures.TENANT
                    if change=='late':
                        get_chat=self.graph.get_chat
                        def late_chat(identity):
                            self.now+=31;return get_chat(identity)
                        self.graph.get_chat=late_chat
                    self.graph.on_list=race
                    self.assertFalse(runtime._release_unknown(self.row(runtime),fixtures.CALLBACK))
                    self.assertEqual(len(self.creates()),1);self.assertEqual(self.witnesses(runtime),[])

    def test_partial_malformed_foreign_late_target_and_same_read_are_not_absence_proof(self):
        for defect in ('partial','malformed','malformed_callback','duplicate_id','foreign','late_target','same_time'):
            with self.subTest(defect=defect):
                self.setUp();runtime=self.seed();self.now+=601
                if defect=='partial':
                    self.graph.subscriptions=lambda:(_ for _ in ()).throw(ApiError('Incomplete paging'))
                    with self.assertRaises(ApiError):runtime._release_unknown(self.row(runtime),fixtures.CALLBACK)
                else:
                    if defect=='malformed':self.graph.remote.append({'id':'malformed'})
                    if defect=='malformed_callback':self.graph.remote[0]['notificationUrl']='invalid-callback'
                    if defect=='duplicate_id':self.graph.remote.append(dict(self.graph.remote[0]))
                    if defect=='same_time':self.graph.advance=False
                    if defect in ('foreign','late_target'):
                        target={'id':'foreign','resource':BAD,'applicationId':'different-app','creatorId':'other-owner',
                                'notificationUrl':NEW,'expirationDateTime':webhooks._utc(self.now+86400)}
                        if defect=='foreign':self.graph.remote.append(target)
                        else:self.graph.on_list=lambda graph:graph.remote.append(target) if target not in graph.remote else None
                    self.assertFalse(runtime._release_unknown(self.row(runtime),fixtures.CALLBACK))
                self.assertEqual(len(self.creates()),1);self.assertEqual(self.witnesses(runtime),[])

    def test_fresh_owner_and_current_source_eligibility_are_required(self):
        for defect in ('owner','guest','removed','unsupported'):
            with self.subTest(defect=defect):
                self.setUp();runtime=self.seed();self.now+=601
                if defect=='owner':self.graph.owner='different-owner'
                elif defect=='guest':self.graph.guest=True
                elif defect=='removed':self.graph.chat_rows=[{'id':'good','chatType':'group'}]
                else:self.graph.chat_rows[0]['chatType']='unknownFutureValue'
                if defect in ('owner','guest'):
                    with self.assertRaises(ApiError):runtime._release_unknown(self.row(runtime),fixtures.CALLBACK)
                else:self.assertFalse(runtime._release_unknown(self.row(runtime),fixtures.CALLBACK))
                self.assertEqual(len(self.creates()),1);self.assertEqual(self.witnesses(runtime),[])

    def test_corrupt_global_binding_and_pending_metadata_still_abort_startup(self):
        for defect in ('binding','pending'):
            with self.subTest(defect=defect):
                self.setUp();runtime=self.seed()
                with runtime._db() as db:
                    key='binding' if defect=='binding' else 'pending_callbacks'
                    value=json.dumps(['wrong',fixtures.USER,fixtures.CLIENT,fixtures.CALLBACK]) if defect=='binding' else json.dumps({BAD:{'url':'file:///private','state':'uncertain'}})
                    db.execute('UPDATE metadata SET value=? WHERE key=?',(value,key))
                with self.assertRaises(ValueError):self.runtime().__enter__()
                self.assertEqual(len(self.creates()),1)


if __name__=='__main__':unittest.main()
