"""Typed Jenkins data and real ledger/model-boundary identity regressions."""
from copy import deepcopy
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'tests')]
import test_teams_assistant_service_workflows as fixtures
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import action_state, jenkins_parameters as parameters
from teams_assistant.knowledge import Source
from teams_assistant.readonly_research import ReadGateway

CONTRACT = ROOT / 'apps/teams-assistant/jenkins-parameters.contract.json'
CONTRACT_SHA256 = '4be6a437f2bb342c5d939f0690e5ee869d47f88ccbbac9a5e2252402660cda6c'


class JenkinsParameterContractTests(unittest.TestCase):
    def test_exact_reference_contract_and_text_vectors(self):
        self.assertEqual(hashlib.sha256(CONTRACT.read_bytes()).hexdigest(), CONTRACT_SHA256)
        contract = json.loads(CONTRACT.read_text())
        self.assertEqual(contract['version'], 1)
        for vector in contract['text_vectors']:
            with self.subTest(vector=vector['id']):
                if vector['allowed']:
                    self.assertEqual(parameters.parameter_text(vector['value'], vector.get('limit', 1000),
                        multiline=vector['multiline']), vector['value'])
                else:
                    with self.assertRaises(ValueError):
                        parameters.parameter_text(vector['value'], vector.get('limit', 1000), multiline=vector['multiline'])

    def test_reference_fingerprint_golden_is_private_key_and_scope_bound(self):
        vector = json.loads(CONTRACT.read_text())['fingerprint_vector']
        key = bytes.fromhex(vector['synthetic_public_test_key_hex'])
        call = lambda definitions, key=key, scope=vector['scope']: parameters.definition_fingerprint(definitions, key, scope=scope)
        self.assertEqual(call(vector['definitions']), vector['expected'])
        reordered = {'DEPLOY_TOKEN': dict(reversed(list(vector['definitions']['DEPLOY_TOKEN'].items())))}
        self.assertEqual(call(reordered), vector['expected'])
        self.assertNotEqual(call(vector['definitions'], key=b'2' * 32), vector['expected'])
        self.assertNotEqual(call(vector['definitions'], scope=vector['scope'] + '/other'), vector['expected'])
        changed = deepcopy(vector['definitions']); changed['DEPLOY_TOKEN']['default'] = 'another-default'
        self.assertNotEqual(call(changed), vector['expected'])


class JenkinsParameterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.ServiceWorkflowTests(); self.case.setUp(); self.addCleanup(self.case.doCleanups)

    def definitions(self, value, kind='TextParameterDefinition'):
        self.case.http.job['property'][0]['parameterDefinitions'].append(
            {'name': 'RELEASE_NOTES', 'type': kind, 'defaultParameterValue': {'value': value}})

    def gateway(self, service):
        gateway = ReadGateway(SimpleNamespace(activity=SimpleNamespace(config=self.case.config),
                                             action_state=self.case.private), 30)
        gateway.server._services = service
        return gateway

    def registered_store(self):
        from teams_assistant.state import Store
        store = Store(self.case.private.parent / 'delivery.sqlite3'); self.addCleanup(store.close)
        self.assertEqual(store.initialize_execution_state(self.case.private)['availability'], 'complete')
        return store

    @staticmethod
    def incoming(store, identity):
        store.ingest_event('fixture-conversation', [{'id': identity, 'sender': 'fixture-requester',
            'question': 'Please check the fixture pipeline result.', 'created': '2026-11-06T11:00:00+00:00',
            'destination': {'kind': 'chat', 'chat_id': 'fixture-conversation'}}])
        return store.db.execute('SELECT key FROM messages WHERE source_id=?', (identity,)).fetchone()[0]

    def test_actual_metadata_and_build_preserve_normal_text_defaults(self):
        for index, text in enumerate(('line1\nline2', 'line1\r\nline2', 'col1\tcol2')):
            with self.subTest(text=index):
                self.case.http.job['property'][0]['parameterDefinitions'] = []
                self.definitions(text)
                sources, _ = self.case.service().jenkins_job(fixtures.JOB)
                self.assertEqual(json.loads(sources[0].text)['parameters'][0]['default'], text)
                session = self.case.session('default-text-' + str(index))
                first = self.case.service().start_jenkins_build(fixtures.JOB, {}, session=session,
                                                               attribution='Requested by Test User')
                body = next(options['body'] for method, _, options in reversed(self.case.http.calls) if method == 'POST')
                self.assertEqual(parse_qs(body.decode(), keep_blank_values=True)['RELEASE_NOTES'], [text])
                repeated = self.case.service().start_jenkins_build(fixtures.JOB, {'RELEASE_NOTES': text}, session=session,
                                                                  attribution='Requested by Test User')
                self.assertEqual(first, repeated)
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.case.http.calls), 3)

    def test_submitted_text_uses_the_real_authoritative_type_on_both_delivery_paths(self):
        self.definitions('saved\nnotes')
        text = 'first\r\nsecond\tcolumn'
        self.case.service().start_jenkins_build(fixtures.JOB, {'BRANCH': 'a', 'RELEASE_NOTES': text},
            session=self.case.session('submitted-text'), attribution='Requested by Test User')
        from unittest.mock import patch
        from teams_assistant.native_delivery import DeliveryBroker
        service = self.case.service()
        with patch.object(fixtures.workflows, 'ServiceWorkflows', return_value=service):
            DeliveryBroker(self.case.private, self.case.config['reply_behavior']).jenkins_build(
                {'kind': 'jenkins_build', 'job': fixtures.JOB, 'params': {'BRANCH': 'a', 'RELEASE_NOTES': text}},
                attribution='Requested by Test User', session=self.case.session('native-submitted-text'),
                admission=lambda: None, config=self.case.config)
        bodies = [parse_qs(options['body'].decode()) for method, _, options in self.case.http.calls if method == 'POST']
        self.assertEqual([item['RELEASE_NOTES'][0] for item in bodies], [text, text])

    def test_string_newlines_and_dangerous_text_controls_still_refuse_before_post(self):
        for index, (kind, text) in enumerate((('StringParameterDefinition', 'line1\nline2'),
                ('TextParameterDefinition', 'line1\x00line2'), ('TextParameterDefinition', 'line1\x1bline2'),
                ('TextParameterDefinition', 'line1\x7fline2'))):
            self.case.http.job['property'][0]['parameterDefinitions'] = []
            self.definitions(text, kind)
            with self.subTest(kind=kind, text=index):
                with self.assertRaises(fixtures.workflows.ServiceWorkflowError):
                    self.case.service().jenkins_job(fixtures.JOB)
                with self.assertRaises(fixtures.workflows.ServiceWorkflowError):
                    self.case.service().start_jenkins_build(fixtures.JOB, {}, session=self.case.session('invalid-' + str(index)),
                                                          attribution='Requested by Test User')
        self.assertFalse(any(method == 'POST' for method, _, _ in self.case.http.calls))

    def protected_job(self):
        self.case.http.job['property'][0]['parameterDefinitions'] = [
            {'name': 'PASSWORD', 'type': 'StringParameterDefinition', 'defaultParameterValue': {'value': '0426'}}]

    @staticmethod
    def old_candidates(public, request):
        result = []
        for candidate in ('0000', '0426', '9999'):
            definitions = deepcopy(public['parameters']); definitions[0]['default'] = candidate
            definitions_digest = hashlib.sha256(json.dumps(definitions, sort_keys=True).encode()).hexdigest()
            target = hashlib.sha256(json.dumps([fixtures.BASE, fixtures.JOB, {}, definitions_digest], sort_keys=True).encode()).hexdigest()
            identity = 'action-jenkins-build-' + hashlib.sha256((request + target).encode()).hexdigest()[:24]
            result.append((definitions_digest, target, identity))
        return result

    def test_actual_emit_and_replayed_new_receipt_have_no_offline_default_oracle(self):
        self.protected_job()
        service = self.case.service(); gateway = self.gateway(service)
        read = gateway.call('read_jenkins_job', {'job': fixtures.JOB})
        public = json.loads(json.loads(read['content'][0]['text'])['sources'][0]['text'])
        self.assertEqual(public['parameters'][0]['default'], '[withheld]')
        session = self.case.session('opaque-oracle')
        source = service.start_jenkins_build(fixtures.JOB, {}, session=session, attribution='Requested by Test User')
        replayed = action_state.retained_attempt(self.case.private, 'opaque-oracle')[1]
        emitted = gateway.server._emit(sources=[source, *session.receipts, *replayed])
        wire = json.dumps([read, emitted, [vars(item) for item in replayed]])
        for candidates in self.old_candidates(public, session.request):
            for derivative in candidates:
                self.assertNotIn(derivative, wire)
        self.assertNotIn('0426', wire)
        self.assertEqual(json.loads(source.text)['identity_version'], 'opaque_hmac_v1')
        self.assertEqual(source, replayed[0])
        self.assertNotIn('PASSWORD', parse_qs(next(options['body'].decode() for method, _, options in self.case.http.calls if method == 'POST')))

    def test_legacy_receipt_projection_removes_old_oracles_without_rewriting_history(self):
        self.protected_job()
        service = self.case.service(); gateway = self.gateway(service)
        public = json.loads(service.jenkins_job(fixtures.JOB)[0][0].text)
        session = self.case.session('legacy-oracle')
        definitions_digest, target, identity = self.old_candidates(public, session.request)[1]
        value = {'kind': 'jenkins_build', 'job': fixtures.JOB, 'queue_id': 42, 'status': 'queued',
            'verified': 'queue_accepted', 'url': fixtures.BASE + '/queue/item/42/', 'attribution': 'Requested by Test User',
            'target': target, 'cleanup_confirmed': True, 'definitions_sha256': definitions_digest,
            'parameters_sha256': hashlib.sha256(b'{}').hexdigest(), 'requester_provenance': 'pending'}
        original = Source(identity, 'Jenkins build queued: ' + fixtures.JOB, json.dumps(value, sort_keys=True), value['url'], 'action')
        session.complete(session.begin('jenkins', {'target': target}), original)
        path = self.case.private / 'actions.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            before = db.execute('SELECT metadata,receipt FROM actions WHERE request=?', (session.request,)).fetchone()
        replayed = action_state.retained_attempt(self.case.private, 'legacy-oracle')[1]
        emitted = gateway.server._emit(sources=[*session.receipts, *replayed])
        wire = json.dumps(emitted)
        for derivative in (definitions_digest, target, identity, value['parameters_sha256']):
            self.assertNotIn(derivative, wire)
        self.assertIn('/queue/item/42/', wire)
        with self.assertRaises(fixtures.workflows.ServiceWorkflowError):
            service.start_jenkins_build(fixtures.JOB, {}, session=session, attribution='Requested by Test User')
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT metadata,receipt FROM actions WHERE request=?', (session.request,)).fetchone(), before)
        self.assertFalse(any(method == 'POST' for method, _, _ in self.case.http.calls))

    def test_private_standalone_key_is_stable_read_only_and_scope_bound(self):
        session = self.case.session('stable-key')
        path = self.case.private / 'actions.sqlite3'
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertIsNone(action_state.private_identity_key(self.case.private))
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
        self.protected_job()
        service = self.case.service()
        receipt = service.start_jenkins_build(fixtures.JOB, {}, session=session, attribution='Requested by Test User')
        key = action_state.private_identity_key(self.case.private)
        self.assertEqual(len(key), 32)
        self.assertEqual(key, action_state.private_identity_key(self.case.private, create=True))
        self.assertEqual(key, action_state.private_identity_key(self.case.private))
        _, _, metadata = service._jenkins_job(fixtures.JOB)
        effective, canonical = service._effective_parameters(metadata['parameters'], {})
        expected = parameters.definition_fingerprint(canonical, key, scope=fixtures.BASE + service._job_path(fixtures.JOB))
        self.assertEqual(json.loads(receipt.text)['definitions_sha256'], expected)
        self.assertNotEqual(expected, parameters.definition_fingerprint(canonical, key, scope=fixtures.BASE + '/job/other'))
        self.assertEqual(effective, {})
        self.assertEqual(action_state.retained_attempt(self.case.private, 'stable-key')[1], [receipt])
        self.assertNotIn(key.hex(), receipt.text)
        self.assertFalse(self.case.session('stable-key').active)

    def test_existing_registered_binding_is_reused_without_standalone_key_or_creation(self):
        from teams_assistant import execution_state as execution
        from teams_assistant.state import Store
        with closing(Store(self.case.private.parent / 'delivery.sqlite3')) as store:
            self.assertEqual(store.initialize_execution_state(self.case.private)['availability'], 'complete')
            binding = execution._binding(self.case.private / execution.BINDING_FILE)
            before = hashlib.sha256((self.case.private / 'actions.sqlite3').read_bytes()).hexdigest()
            self.assertEqual(action_state.private_identity_key(self.case.private), bytes.fromhex(binding['token']))
            self.assertEqual(action_state.private_identity_key(self.case.private, create=True), bytes.fromhex(binding['token']))
            self.assertEqual(hashlib.sha256((self.case.private / 'actions.sqlite3').read_bytes()).hexdigest(), before)
            with closing(sqlite3.connect(self.case.private / 'actions.sqlite3')) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='private_identity_keys'").fetchone())

    def test_partial_registered_binding_and_corrupt_standalone_key_never_get_fallbacks(self):
        self.case.session('key-corruption')
        action_state.private_identity_key(self.case.private, create=True)
        path = self.case.private / 'actions.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute('UPDATE private_identity_keys SET key=?', (b'short',))
        for create in (False, True):
            with self.assertRaises(action_state.ActionStateError):
                action_state.private_identity_key(self.case.private, create=create)
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute('UPDATE private_identity_keys SET key=?', (b'k' * 32,))
        # Registration evidence always forbids a standalone fallback.
        (self.case.private / 'execution-binding.json').write_text('{}')
        for create in (False, True):
            with self.assertRaises(action_state.ActionStateError):
                action_state.private_identity_key(self.case.private, create=create)

    def test_registered_build_annotation_and_followup_keep_completed_evidence_actionable(self):
        from teams_assistant import execution_state as execution
        store = self.registered_store(); request = self.incoming(store, 'build-request')
        session = action_state.ActionSession(self.case.private, request)
        service = self.case.service()
        queued = service.start_jenkins_build(fixtures.JOB, {'BRANCH': 'a'}, session=session,
                                            attribution='Requested by Original User')
        self.case.http.queue['executable'] = {'number': 7, 'url': self.case.http.build['url']}
        annotation = service.annotate_jenkins_build(fixtures.JOB, 42, session=session)
        self.assertEqual(action_state.completed_receipts(self.case.private, request), [queued, annotation])
        next_request = self.incoming(store, 'followup-request')
        context = execution.inspect_context(self.case.private, next_request, 'fixture-requester')
        self.assertFalse(context['read_only'])
        self.assertEqual(context['availability'], 'complete')
        self.assertEqual({item['kind'] for item in context['attempts']}, {'jenkins', 'jenkins_annotation'})
        self.assertEqual({item['state'] for item in context['attempts']}, {'completed'})
        ordinal = session.begin('jenkins', {'target': json.loads(queued.text)['target']})
        self.assertTrue(execution.inspect_context(self.case.private, next_request, 'fixture-requester')['read_only'])
        session.hold(ordinal, reason='jenkins_build: synthetic pipeline result is unknown')
        self.assertTrue(execution.inspect_context(self.case.private, next_request, 'fixture-requester')['read_only'])

    def test_registered_legacy_context_fingerprint_has_no_old_dictionary_oracle(self):
        from teams_assistant import execution_state as execution
        store = self.registered_store(); request = self.incoming(store, 'legacy-build-request')
        self.protected_job(); service = self.case.service()
        public = json.loads(service.jenkins_job(fixtures.JOB)[0][0].text)
        session = action_state.ActionSession(self.case.private, request)
        candidates = self.old_candidates(public, session.request)
        old_values = []
        for definitions_digest, target, identity in candidates:
            value = {'kind': 'jenkins_build', 'job': fixtures.JOB, 'queue_id': 42, 'status': 'queued',
                'verified': 'queue_accepted', 'url': fixtures.BASE + '/queue/item/42/', 'attribution': 'Requested by Test User',
                'target': target, 'cleanup_confirmed': True, 'definitions_sha256': definitions_digest,
                'parameters_sha256': hashlib.sha256(b'{}').hexdigest(), 'requester_provenance': 'pending'}
            old_values.append(Source(identity, 'Jenkins build queued: ' + fixtures.JOB, json.dumps(value, sort_keys=True), value['url'], 'action'))
        original = old_values[1]
        session.complete(session.begin('jenkins', {'target': json.loads(original.text)['target']}), original)
        next_request = self.incoming(store, 'legacy-followup')
        context = execution.inspect_context(self.case.private, next_request, 'fixture-requester')
        self.assertFalse(context['read_only'])
        wire = json.dumps(context)
        for old in old_values:
            self.assertNotIn(execution._digest(action_state._receipt(old)), wire)
        projected = {execution._digest(action_state._receipt(action_state.public_receipt(old))) for old in old_values}
        self.assertEqual(len(projected), 1)
        self.assertEqual(context['attempts'][0]['receipt_ref'], next(iter(projected)))

    def test_annotation_private_description_derivatives_are_opaque_in_actual_and_replayed_sources(self):
        service = self.case.service(); session = self.case.session('annotation-oracle')
        line = 'Requested by Original User'
        service.start_jenkins_build(fixtures.JOB, {'BRANCH': 'a'}, session=session, attribution=line)
        self.case.http.queue['executable'] = {'number': 7, 'url': self.case.http.build['url']}
        self.case.http.build['description'] = 'Build reference 0426'
        receipt = service.annotate_jenkins_build(fixtures.JOB, 42, session=session)
        wire = json.dumps(self.gateway(service).server._emit(sources=[receipt, *session.receipts,
            *action_state.retained_attempt(self.case.private, 'annotation-oracle')[1]]))
        for candidate in ('0000', '0426', '9999'):
            before = hashlib.sha256(('Build reference ' + candidate).encode()).hexdigest()
            after = hashlib.sha256(('Build reference ' + candidate + '\n' + line).encode()).hexdigest()
            target = hashlib.sha256(json.dumps([fixtures.BASE, fixtures.JOB, 42, 7, before, after]).encode()).hexdigest()
            identity = 'action-jenkins-annotation-' + hashlib.sha256((session.request + target).encode()).hexdigest()[:24]
            for derivative in (before, after, target, identity):
                self.assertNotIn(derivative, wire)
        self.assertNotIn('0426', wire)
        self.assertEqual(json.loads(receipt.text)['identity_version'], 'opaque_hmac_v1')

    def test_legacy_annotation_projection_removes_description_hashes_and_old_source_id(self):
        session = self.case.session('legacy-annotation-oracle')
        line = 'Requested by Original User'
        before = hashlib.sha256(b'Build reference 0426').hexdigest()
        after = hashlib.sha256(('Build reference 0426\n' + line).encode()).hexdigest()
        target = hashlib.sha256(json.dumps([fixtures.BASE, fixtures.JOB, 42, 7, before, after]).encode()).hexdigest()
        identity = 'action-jenkins-annotation-' + hashlib.sha256((session.request + target).encode()).hexdigest()[:24]
        value = {'kind': 'jenkins_annotation', 'job': fixtures.JOB, 'queue_id': 42, 'build_number': 7,
            'url': self.case.http.build['url'], 'verified': 'remote_requester_provenance', 'requester_count': 1,
            'attribution_sha256': hashlib.sha256(line.encode()).hexdigest(), 'before_sha256': before,
            'after_sha256': after, 'cleanup_confirmed': True}
        original = Source(identity, 'Jenkins requester metadata verified: ' + fixtures.JOB,
                          json.dumps(value, sort_keys=True), value['url'], 'action')
        session.complete(session.begin('jenkins_annotation', {'target': target}), original)
        replayed = action_state.retained_attempt(self.case.private, 'legacy-annotation-oracle')[1]
        projected = action_state.public_receipt(original)
        action_state._receipt(projected)
        wire = json.dumps(self.gateway(self.case.service()).server._emit(sources=[*session.receipts, *replayed]))
        for derivative in (before, after, target, identity): self.assertNotIn(derivative, wire)
        self.assertEqual(replayed, [projected])
        self.assertEqual(json.loads(projected.text)['verified'], 'remote_requester_provenance')


if __name__ == '__main__':
    unittest.main()
