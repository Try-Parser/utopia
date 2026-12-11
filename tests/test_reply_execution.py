"""Related replies retain real execution barriers across authenticated participants."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'scripts'), str(ROOT/'tests')]
import test_teams_assistant_execution_state as base
import test_reply_followups as replies
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import execution_state as execution
from teams_assistant.action_state import ActionSession, ActionStateError
from teams_assistant.provider import LocalAI
from teams_assistant.provider import BrainUnavailable, NativeWithheld, ProviderError
from teams_assistant.knowledge import Knowledge, Source
from teams_assistant.native_agent import OWNED_READ_TOOLS
from teams_assistant.state import Store, StateError
from test_teams_assistant_provider import Registry


class RelatedExecutionTests(unittest.TestCase):
    setUp = base.ExecutionStateTests.setUp
    profile = base.ExecutionStateTests.profile
    action = base.ExecutionStateTests.action

    def message(self,store,identity,sender='A',conversation='chat-one',parent=None):
        store.ingest_event(conversation,[{'id':identity,'sender':sender,'question':'Inspect the fixture task.',
            'created':datetime.fromtimestamp(self.now,timezone.utc).isoformat(),
            'destination':{'kind':'chat','chat_id':conversation},'parent_key':parent}])
        return store.db.execute('SELECT key FROM messages WHERE source_id=? AND conversation=?',
                                (identity,conversation)).fetchone()[0]

    def test_all_twelve_dependency_vectors(self):
        path=ROOT/'apps/teams-assistant/reply-execution.contract.json'
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         '37574b8e109addf55c6a34905916fa5baadae8378430f9e64c64ed5f08a15596')
        vectors=json.loads(path.read_text())['golden'];self.assertEqual(len(vectors),12)
        for vector in vectors:
            with self.subTest(vector=vector['id']):
                store,actions=self.profile(vector['id'])
                parent=self.message(store,'parent')
                relation=vector.get('relation','direct')
                ancestor_state=vector.get('ancestor_state','held')
                if ancestor_state!='none':
                    self.action(actions,parent,ancestor_state,'native' if ancestor_state=='completed' else 'atlassian')
                target=parent
                if relation=='transitive':target=self.message(store,'middle',sender='B',parent=parent)
                if relation=='overflow':
                    for number in range(execution.MAX_ANCESTRY):
                        target=self.message(store,'node-'+str(number),parent=target)
                current=self.message(store,'current',sender='C',
                    conversation='chat-two' if relation=='different_conversation' else 'chat-one',
                    parent=None if relation in ('unrelated','different_conversation') else target)
                with store.db:
                    if relation=='unknown':store.db.execute('UPDATE request_contexts SET known=0 WHERE source_key=?',(parent,))
                    elif relation=='missing':store.db.execute('DELETE FROM request_contexts WHERE source_key=?',(parent,))
                    elif relation=='cycle':store.db.execute('UPDATE request_contexts SET parent_key=? WHERE source_key=?',(current,parent))
                observed=execution.inspect_context(actions,current,'C')
                self.assertEqual(observed['read_only'],vector['read_only'])
                if relation in ('unknown','missing','cycle','overflow'):
                    self.assertEqual(observed['availability'],'incomplete')

    def fixture(self,*,progress=True,mentioned=False):
        f=replies.FollowupTests();f.setUp();self.addCleanup(f.doCleanups)
        members=f.graph.members
        f.graph.members=lambda chat:members(chat)+[{'userId':'participant-B','tenantId':replies.TENANT}]
        old=f.seed_response(source='original-A',identity='progress-A',progress=progress)
        f.graph.context_rows.append(replies.message('progress-A','me',900,'I am checking the original task.'))
        value=replies.followup(target='progress-A',mentions=replies.MENTION if mentioned else None)
        value['from']['user']['id']='participant-B'
        row=f.admit(value);self.assertIsNotNone(row)
        f.worker._turn_inputs(row,replies.DEST)
        self.assertEqual(f.store.request_parent(row['key']),old['key'])
        return f,old,row

    def hold(self,f,parent):
        session=ActionSession(f.actions,parent['key'],mode='native')
        ordinal=session.begin('atlassian',{'operation':'jira_comment','target':hashlib.sha256(b'PROJ-123').hexdigest()})
        session.hold(ordinal,reason='POST outcome unknown')
        return session

    def test_actual_progress_and_final_receipts_with_and_without_mention_inherit_hold(self):
        for progress in (True,False):
            for mentioned in (True,False):
                with self.subTest(progress=progress,mentioned=mentioned):
                    f,parent,current=self.fixture(progress=progress,mentioned=mentioned)
                    session=self.hold(f,parent)
                    observed=execution.inspect_context(f.actions,current['key'],'participant-B')
                    self.assertTrue(observed['read_only'])
                    self.assertIn(hashlib.sha256(parent['key'].encode()).hexdigest(),observed['related_request_refs'])
                    ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
                    ai._native_run=Mock(side_effect=AssertionError('Related hold must stop native'))
                    ai._read_only_reconcile=Mock(return_value=({'decision':'answer','reply':'The earlier outcome remains unconfirmed.'},[]))
                    knowledge=replies.FakeKnowledge();knowledge.action_state=f.actions
                    with patch('teams_assistant.native_agent.load_native_completion',side_effect=AssertionError('No unsafe restore')):
                        self.assertIsNone(ai.native_cached_completion(knowledge,current['key'],current['question']))
                    ai.investigate(current['question'],knowledge,request_id=current['key'],
                        requester={'id':'participant-B','name':'B','url':'https://teams.microsoft.com/l/message/chat/current','owner':False})
                    ai._native_run.assert_not_called();ai._read_only_reconcile.assert_called_once()
                    with self.assertRaises(ActionStateError):ActionSession(f.actions,current['key'],mode='native')
                    self.assertEqual(session.status()['held'],1)

    def test_late_parent_hold_blocks_an_already_reserved_action_session(self):
        f,parent,current=self.fixture()
        second=ActionSession(f.actions,current['key'],mode='native')
        original=self.hold(f,parent)
        with self.assertRaises(ActionStateError):
            second.begin('atlassian',{'operation':'jira_comment','target':hashlib.sha256(b'PROJ-123').hexdigest()})
        self.assertEqual(sum(second.status()[key] for key in ('completed','pending','held','failed')),0)
        self.assertEqual(original.status()['held'],1)

    def test_uncertain_parent_delivery_and_missing_legacy_context_remain_restrictive(self):
        f,parent,current=self.fixture()
        f.store.update(parent['key'],'uncertain')
        observed=execution.inspect_context(f.actions,current['key'],'participant-B')
        self.assertTrue(observed['read_only'])
        self.assertTrue(any(row['kind']=='teams_reply' for row in observed['attempts']))
        with f.store.db:f.store.db.execute('DELETE FROM request_contexts WHERE source_key=?',(parent['key'],))
        self.assertTrue(execution.inspect_context(f.actions,current['key'])['read_only'])

    def test_real_persisted_completion_cannot_restore_or_deliver_after_parent_hold_and_restart(self):
        import test_teams_assistant_native_agent as native_fixtures
        from teams_assistant.native_agent import load_native_completion
        f,parent,current=self.fixture()
        native=native_fixtures.NativeAgentTests();native.setUp();self.addCleanup(native.doCleanups)
        native.private=f.actions;native_fixtures.fresh_listing(native.private)
        canary='A completed draft before the parent outcome became uncertain.'
        runner=native_fixtures.Runner(result=native_fixtures.final(reply=canary))
        native.agent(runner).investigate(current['question'],request_id=current['key'])
        self.assertEqual(load_native_completion(f.actions,current['key'],current['question'])[0]['reply'],canary)
        f.store.record_execution_mode(current['key'],False)
        f.store.update(current['key'],'prepared',reply=canary)
        self.hold(f,parent)
        ledger=replies.IntakeParentPersistenceTests.ledger(f.actions)
        replies.IntakeParentPersistenceTests.restart(f)
        knowledge=replies.FakeKnowledge();knowledge.action_state=f.actions;f.worker.knowledge=knowledge
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
        self.assertIsNone(ai.native_cached_completion(knowledge,current['key'],current['question']))
        self.assertFalse(f.worker._can_send(f.store.get(current['key']),replies.DEST))
        self.assertEqual(f.store.get(current['key'])['state'],'queued')
        self.assertEqual(f.graph.sent,[])
        self.assertEqual(replies.IntakeParentPersistenceTests.ledger(f.actions),ledger)
        self.assertEqual(len(runner.calls),1)

    def test_dependency_survives_payload_pruning_and_cannot_be_rebound(self):
        f,parent,current=self.fixture()
        with self.assertRaises(StateError):f.store.bind_request_parent(current['key'],None)
        f.now[0]+=15*86400;f.store.prune()
        self.assertEqual(f.store.request_parent(current['key']),parent['key'])
        self.assertIsNone(f.store.request_parent(parent['key']))
        self.assertFalse(execution.inspect_context(f.actions,current['key'])['read_only'])

    def test_additive_upgrade_keeps_unknown_history_restrictive_and_new_unrelated_scope_healthy(self):
        store,actions=self.profile('upgrade')
        original=self.message(store,'old-A')
        self.action(actions,original,'held')
        with store.db:store.db.execute('DROP TABLE request_contexts')
        path=store.path;store.close()
        upgraded=Store(path,clock=lambda:self.now);self.addCleanup(upgraded.close)
        self.assertTrue(execution.inspect_context(actions,original)['read_only'])
        current=self.message(upgraded,'new-B',sender='B')
        self.assertFalse(execution.inspect_context(actions,current,'B')['read_only'])
        related=self.message(upgraded,'related-B',sender='B',parent=original)
        self.assertTrue(execution.inspect_context(actions,related,'B')['read_only'])

    def test_real_mention_with_ambiguous_receipt_is_addressed_but_cannot_grant_execution(self):
        f=replies.FollowupTests();f.setUp();self.addCleanup(f.doCleanups)
        members=f.graph.members
        f.graph.members=lambda chat:members(chat)+[{'userId':'participant-B','tenantId':replies.TENANT}]
        f.seed_response(source='duplicate-source',identity='bot-parent')
        value=replies.followup(mentions=replies.MENTION);value['from']['user']['id']='participant-B'
        current=f.admit(value);self.assertIsNotNone(current)
        f.worker._turn_inputs(current,replies.DEST)
        self.assertTrue(current['_explicit_mention'])
        self.assertTrue(execution.inspect_context(f.actions,current['key'],'participant-B')['read_only'])
        with self.assertRaises(ActionStateError):ActionSession(f.actions,current['key'],mode='native')

    def test_historical_cached_native_work_cannot_promote_unknown_dependency_to_clean(self):
        import test_teams_assistant_native_agent as native_fixtures
        f,parent,current=self.fixture()
        native=native_fixtures.NativeAgentTests();native.setUp();self.addCleanup(native.doCleanups)
        native.private=f.actions;native_fixtures.fresh_listing(native.private)
        runner=native_fixtures.Runner(result=native_fixtures.final(reply='A historical completed draft.'))
        native.agent(runner).investigate(current['question'],request_id=current['key'])
        with f.store.db:f.store.db.execute('UPDATE request_contexts SET parent_key=NULL,known=0 WHERE source_key=?',(current['key'],))
        knowledge=replies.FakeKnowledge();knowledge.action_state=f.actions;f.worker.knowledge=knowledge
        f.worker._turn_inputs(current,replies.DEST)
        self.assertTrue(execution.inspect_context(f.actions,current['key'],'participant-B')['read_only'])
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
        self.assertIsNone(ai.native_cached_completion(knowledge,current['key'],current['question']))
        self.assertEqual(len(runner.calls),1)

    def test_real_mention_never_drops_matched_dependency_when_parent_validation_fails(self):
        scenarios=('403','404','410','deleted','wrong_author','wrong_id','future')
        for scenario in scenarios:
            with self.subTest(parent=scenario):
                f=replies.FollowupTests();f.setUp();self.addCleanup(f.doCleanups)
                members=f.graph.members
                f.graph.members=lambda chat:members(chat)+[{'userId':'participant-B','tenantId':replies.TENANT}]
                original=f.seed_response(source='original-A',identity='progress-A',progress=True)
                session=self.hold(f,original)
                parent=replies.message('progress-A','me',900,'Original task progress.')
                if scenario=='deleted':parent['deletedDateTime']='1970-01-01T00:16:00Z'
                if scenario=='wrong_author':parent['from']['user']['id']='colleague'
                if scenario=='wrong_id':parent['id']='different'
                if scenario=='future':parent['createdDateTime']=datetime.fromtimestamp(1090,timezone.utc).isoformat()
                getter=f.graph.get_chat_message
                def read(chat,identity,*,_scenario=scenario,_parent=parent,_getter=getter):
                    if identity!='progress-A':return _getter(chat,identity)
                    if _scenario.isdigit():raise replies.ApiError('Synthetic unavailable parent',status=int(_scenario))
                    return dict(_parent)
                f.graph.get_chat_message=read
                value=replies.followup(target='progress-A',mentions=replies.MENTION)
                value['from']['user']['id']='participant-B'
                current=f.admit(value);self.assertIsNotNone(current)
                self.assertEqual(f.store.request_parent(current['key'],require_known=False),original['key'])
                knowledge=replies.FakeKnowledge();knowledge.action_state=f.actions;f.worker.knowledge=knowledge
                f.worker._turn_inputs(current,replies.DEST)
                observed=execution.inspect_context(f.actions,current['key'],'participant-B')
                self.assertTrue(observed['read_only']);self.assertEqual(observed['availability'],'incomplete')
                self.assertFalse(observed['coverage']['complete'])
                original_ref=hashlib.sha256(original['key'].encode()).hexdigest()
                self.assertTrue(any(row['request_ref']==original_ref and row['state']=='held' for row in observed['attempts']))
                self.assertTrue(current['_explicit_mention'])
                with self.assertRaises(ActionStateError):ActionSession(f.actions,current['key'],mode='native')
                f.ai.engagement='ignore';f.worker.process()
                self.assertEqual(len(f.graph.sent),1)
                self.assertEqual(session.status()['held'],1)


class ConversationalIntegrityReconciliationTests(unittest.TestCase):
    """A real newly held request gets fresh broker reads, never native replay."""
    setUp = base.ExecutionStateTests.setUp
    profile = base.ExecutionStateTests.profile
    message = base.ExecutionStateTests.message

    def fixture(self, *, budget=20, failure_reason='integrity_alarm'):
        self.case_count = getattr(self, 'case_count', 0) + 1
        store, actions = self.profile('profile-'+str(self.case_count))
        question = 'Where is the account relationship defined in our order schema?'
        request = self.message(store, 'schema-question', question=question)
        project = self.root / ('schema-project-'+str(self.case_count)); (project / 'src').mkdir(parents=True)
        source = project / 'src/schema.py'
        source.write_text('ORDER_TABLE = "orders"\nACCOUNT_TABLE = "accounts"\nORDER_ACCOUNT_FIELD = "account_id"\n')
        knowledge = Knowledge({'reply_behavior': {'work_folders': [str(project)]}}, action_state=actions)
        knowledge.activity.roots = {}
        ai = LocalAI({'provider': 'codex', 'reply_behavior': {'native_runs_per_sender_hour': budget}},
                     registry=Registry(('codex',)))
        requester = {'id': 'coworker-one', 'owner': False,
                     'url': 'https://teams.microsoft.com/l/message/chat-one/schema-question'}
        captured = {}
        self.held_fixture = actions, captured
        def native(*args, **kwargs):
            from teams_assistant.native_audit import NativeBudget
            budget_state = NativeBudget(actions, {'native_runs_per_sender_hour': budget})
            reservation = budget_state.reserve(requester['id'])
            self.assertTrue(reservation['allowed'])
            self.assertFalse(execution.inspect_context(actions, request, requester['id'])['read_only'])
            session = ActionSession(actions, request, mode='native')
            ordinal = session.begin('native', {'provider': 'codex', 'run': 'a'*24, 'workspace': 'b'*64})
            session.hold(ordinal, reason=failure_reason + ': observed local baseline change')
            self.assertTrue(budget_state.release(reservation['token']))
            captured['ledger'] = self.ledger(actions)
            return ({'decision': 'blocked', 'reply': 'UNSAFE_NATIVE_ANSWER_CANARY'},
                    [Source('native-run-'+'a'*24, 'Held native content', 'UNSAFE_NATIVE_SOURCE_CANARY', '', 'native')],
                    {'held': True, 'failure_reason': failure_reason})
        ai._native_run = Mock(side_effect=native)
        original_gateway = ai._read_only_gateway
        gateways = []
        def gateway(*args):
            value = original_gateway(*args)
            self.assertIsNone(value.server.action_session)
            self.assertTrue(set(value.server.tool_names) <= set(OWNED_READ_TOOLS))
            gateways.append(value)
            return value
        ai._read_only_gateway = Mock(side_effect=gateway)
        return ai, knowledge, store, actions, request, requester, question, captured, gateways, source

    @staticmethod
    def ledger(actions):
        with closing(sqlite3.connect(actions / 'actions.sqlite3')) as db:
            return {name: db.execute('SELECT * FROM '+name+' ORDER BY rowid').fetchall()
                    for name in ('attempts', 'actions')}

    def infer(self, task, question, history, sources, **kwargs):
        self.assertEqual(task, 'read_only_research')
        self.assertNotIn('UNSAFE_NATIVE_', json.dumps([question, history, sources, kwargs]))
        research = kwargs['research']
        self.assertEqual(research['coordinator']['availability'], 'complete')
        # Current rows are deliberately excluded from inspect_context; the
        # exact-request attempt barrier and immutable read inventory still apply.
        actions, captured = self.held_fixture
        self.assertEqual(self.ledger(actions), captured['ledger'])
        if research['coordinator']['read_only']:
            self.assertTrue(any(row['state'] == 'held' for row in research['coordinator']['attempts']))
        self.assertTrue({tool['name'] for tool in research['tools']} <= set(OWNED_READ_TOOLS))
        exchanges = research['exchanges']
        if not exchanges:
            return {'kind': 'tool', 'tool': 'list_workspaces', 'arguments_json': '{}', 'final_json': ''}
        if len(exchanges) == 1:
            response = json.loads(exchanges[0]['result_json'])
            payload = json.loads(response['content'][0]['text'])
            return {'kind': 'tool', 'tool': 'read_work_file', 'arguments_json': json.dumps({
                'workspace_id': payload['workspaces'][0]['id'], 'path': 'src/schema.py'}), 'final_json': ''}
        self.assertEqual(len(sources), 1)
        self.assertIn('ORDER_ACCOUNT_FIELD', sources[0]['text'])
        identity = sources[0]['id']
        field = 'fresh_account_id' if 'fresh_account_id' in sources[0]['text'] else 'account_id'
        return {'kind': 'final', 'tool': '', 'arguments_json': '{}', 'final_json': json.dumps({
            'decision': 'answer', 'reply': 'The current order schema uses '+field+' for its account relationship ['+identity+'].',
            'source_ids': [identity]})}

    def test_same_id_retry_after_transient_read_failure_restores_hold_and_reads_fresh_without_native_replay(self):
        ai, knowledge, _, actions, request, requester, question, captured, gateways, source = self.fixture()
        def transient(task, question, history, sources, **kwargs):
            if len(kwargs['research']['exchanges']) == 2:
                raise ProviderError('Read-only provider temporarily unavailable.')
            return self.infer(task, question, history, sources, **kwargs)
        ai._infer = Mock(side_effect=transient)
        with self.assertRaises(ProviderError):
            ai.investigate(question, knowledge, request_id=request, requester=requester, conversational=True)
        self.assertEqual(gateways[0].server.calls, 2)
        self.assertEqual(self.ledger(actions), captured['ledger'])
        restored = ai.native_cached_completion(knowledge, request, question)
        self.assertTrue(restored[2]['held'])
        self.assertEqual(restored[2]['failure_reason'], 'integrity_alarm')
        # A new current read must see this independent source update, rather
        # than the first failed gateway's observations or the held native answer.
        source.write_text(source.read_text().replace('"account_id"', '"fresh_account_id"'))
        current = source.read_bytes()
        ai._infer = Mock(side_effect=self.infer)
        answer, sources = ai.investigate(question, knowledge, request_id=request, requester=requester, conversational=True)
        self.assertIn('fresh_account_id', answer['reply'])
        self.assertIn('fresh_account_id', sources[0].text)
        self.assertEqual(answer['source_ids'], [sources[0].id])
        self.assertNotEqual(gateways[0].sources[0].id, sources[0].id)
        self.assertNotIn('UNSAFE_NATIVE_', json.dumps([answer, [vars(value) for value in sources]]))
        ai._native_run.assert_called_once()
        self.assertEqual([gateway.server.calls for gateway in gateways], [2, 2])
        self.assertEqual(ai._infer.call_count, 3)
        self.assertEqual(self.ledger(actions), captured['ledger'])
        self.assertEqual(source.read_bytes(), current)
        retry = ActionSession(actions, request, mode='native')
        self.assertFalse(retry.active)
        with self.assertRaises(ActionStateError):
            retry.begin('native', {'provider': 'codex', 'run': 'c'*24, 'workspace': 'd'*64})

    def test_cached_prior_uncertain_keeps_existing_safe_reconciliation_policy(self):
        ai, knowledge, _, actions, request, requester, question, captured, gateways, _ = self.fixture(
            failure_reason='prior_uncertain')
        ai._infer = Mock(side_effect=self.infer)
        for _ in range(2):
            answer, _ = ai.investigate(question, knowledge, request_id=request, requester=requester, conversational=False)
            self.assertIn('account_id', answer['reply'])
            self.assertEqual(self.ledger(actions), captured['ledger'])
        ai._native_run.assert_called_once()
        self.assertEqual([gateway.server.calls for gateway in gateways], [2, 2])

    def test_current_integrity_hold_gets_useful_fresh_code_reads_and_never_replays_native(self):
        ai, knowledge, store, actions, request, requester, question, captured, gateways, source = self.fixture()
        before = source.read_bytes()
        ai._infer = Mock(side_effect=self.infer)
        for index in range(2):
            current = request if index == 0 else self.message(store, 'schema-followup', question=question)
            result = ai.investigate(question, knowledge, request_id=current, requester=requester, conversational=True)
            answer, sources = result
            self.assertFalse(result.native)   # A read-only reconciliation, never a native run.
            self.assertEqual(answer['decision'], 'answer')
            self.assertIn('account_id', answer['reply'])
            self.assertEqual(answer['source_ids'], [sources[0].id])
            self.assertEqual(sources[0].origin, 'local')
            self.assertNotIn('UNSAFE_NATIVE_', json.dumps([answer, [vars(value) for value in sources]]))
            self.assertEqual(self.ledger(actions), captured['ledger'])
            if index:
                self.assertTrue(execution.inspect_context(actions, current, requester['id'])['read_only'])
                with self.assertRaises(ActionStateError): ActionSession(actions, current, mode='native')
            retry = ActionSession(actions, request, mode='native')
            self.assertFalse(retry.active)
            with self.assertRaises(ActionStateError):
                retry.begin('native', {'provider': 'codex', 'run': 'c'*24, 'workspace': 'd'*64})
        ai._native_run.assert_called_once()
        self.assertEqual(len(gateways), 2)
        self.assertEqual([gateway.server.calls for gateway in gateways], [2, 2])
        self.assertEqual(ai._infer.call_count, 6)
        self.assertEqual(source.read_bytes(), before)

    def test_failed_research_budget_or_write_proposal_keeps_the_native_hold_and_safe_retry(self):
        from teams_assistant.engine import generation_failure
        for failure in ('inference', 'budget', 'write'):
            with self.subTest(failure=failure):
                ai, knowledge, store, actions, request, requester, question, captured, gateways, _ = self.fixture(
                    budget=1 if failure == 'budget' else 20)
                ai._infer = Mock(side_effect=ProviderError('Provider unavailable for checked reply.')) if failure == 'inference' else Mock(
                    return_value={'kind': 'tool', 'tool': 'edit_work_file', 'arguments_json': '{}', 'final_json': ''})
                with self.assertRaises(ProviderError) as caught:
                    ai.investigate(question, knowledge, request_id=request, requester=requester, conversational=True)
                self.assertEqual(self.ledger(actions), captured['ledger'])
                retry = ActionSession(actions, request, mode='native')
                self.assertFalse(retry.active)
                with self.assertRaises(ActionStateError):
                    retry.begin('native', {'provider': 'codex', 'run': 'c'*24, 'workspace': 'd'*64})
                self.assertEqual(generation_failure(caught.exception, None)[0], 'queued')
                self.assertEqual(store.get(request)['state'], 'queued')
                ai._native_run.assert_called_once()
                if failure == 'budget':
                    self.assertIsInstance(caught.exception, BrainUnavailable)
                    ai._read_only_gateway.assert_not_called(); ai._infer.assert_not_called()
                    with self.assertRaises(BrainUnavailable):
                        ai.investigate(question, knowledge, request_id=request, requester=requester, conversational=True)
                    ai._native_run.assert_called_once()
                    ai._read_only_gateway.assert_not_called(); ai._infer.assert_not_called()
                    self.assertEqual(self.ledger(actions), captured['ledger'])
                else:
                    self.assertEqual(gateways[0].server.calls, 0)

    def test_nonconversational_integrity_hold_does_not_enter_safe_response_fallback(self):
        for conversational, reason in ((False, 'integrity_alarm'), (True, 'timeout')):
            with self.subTest(conversational=conversational, reason=reason):
                ai, knowledge, _, actions, request, requester, question, captured, _, _ = self.fixture(failure_reason=reason)
                ai._infer = Mock(side_effect=AssertionError('No response fallback for this native hold'))
                for _ in range(2):
                    with self.assertRaises(NativeWithheld):
                        ai.investigate(question, knowledge, request_id=request, requester=requester, conversational=conversational)
                ai._read_only_gateway.assert_not_called(); ai._infer.assert_not_called()
                ai._native_run.assert_called_once()
                self.assertEqual(self.ledger(actions), captured['ledger'])


if __name__=='__main__':unittest.main()
