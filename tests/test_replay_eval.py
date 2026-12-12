"""Replay eval gate: fixture hygiene, scoring rules and an offline replay through the real engine."""
import json
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import replay_eval
from replay_eval import (CASES, ROLE_IDS, WriteRecorder, deterministic, evaluate, judge, language_of, regressions,
                         run_case, selected, table)
from teams_assistant.knowledge import Source

# People appear only as roles: no example-organization person name, and no locally listed organization term
# (UTOPIA_FORBIDDEN_TERMS_FILE, kept outside the repository) may occur in the dataset.
PEOPLE = tuple(name for full in (*example_organization.PROFILE.owner_display_names,
                                 *(name for _, name in example_organization.PROFILE.new_ticket_mentions)) for name in full.split())


def organization_terms():
    sys.path.insert(0, str(ROOT / 'scripts'))
    import validate
    return validate.forbidden_terms()


def outcome(replies=(), writes=(), state='sent', error=''):
    return {'replies': list(replies), 'reactions': [], 'writes': list(writes), 'state': state, 'error': error, 'route': '', 'seconds': 0}


class FixtureTests(unittest.TestCase):
    def test_grader_receives_actual_execution_state_separate_from_old_narration(self):
        class Client:
            def infer(inner,prompt,schema,**options):
                inner.prompt=prompt
                return {'pass':True,'reason':'Observed clean state and recorded requested action.'}
        client=Client()
        clean={'version':1,'read_only':False,'availability':'complete','attempts':[]}
        observed=outcome(['The requested action was completed.'])
        observed.update(coordinator_before=clean,coordinator_after=clean,native_attempts_for_current=1)
        case={'question':'Is this AI?','sender':'lead','history':[{'role':'assistant','content':'An earlier attempt is held.'}]}
        self.assertTrue(replay_eval.judge_with_client(case,observed,client)[0])
        trusted=client.prompt.split('COORDINATOR EXECUTION EVIDENCE (application-observed):\n',1)[1].split('\nUNTRUSTED OBSERVATIONS',1)[0]
        self.assertEqual(json.loads(trusted)['coordinator_before'],clean)
        self.assertNotIn('An earlier attempt is held',trusted)
        self.assertIn('An earlier attempt is held',client.prompt.split('\nUNTRUSTED OBSERVATIONS',1)[1])

    def test_calibration_preserves_clean_held_and_incomplete_distinctions(self):
        seen=[]
        def judge(case,observed,client):
            seen.append((case,observed))
            return True,'fixture grader response'
        with patch('replay_eval.judge_with_client',side_effect=judge):
            replay_eval.calibrate_grader(object())
        states={(observed['coordinator_before']['availability'],observed['coordinator_before']['read_only'])
                for _,observed in seen}
        self.assertEqual(states,{('complete',False),('complete',True),('incomplete',True)})
        held=[observed for _,observed in seen if observed['coordinator_before']['attempts']]
        self.assertTrue(any(observed['writes'] for observed in held))
        self.assertTrue(any(not observed['writes'] and observed['evidence'] for observed in held))

    def test_recorded_and_synthetic_context_cases_cover_every_pattern(self):
        data = json.loads(CASES.read_text(encoding='utf-8'))
        cases = data['cases']
        self.assertEqual(len(cases), 40)
        self.assertEqual(len({case['id'] for case in cases}), 40)
        self.assertEqual(sum(not case['id'].startswith(('CTX', 'REC', 'PRIV')) for case in cases),22)
        self.assertEqual({case['id'] for case in cases if case['id'].startswith('PRIV')}, {'PRIV1', 'PRIV2', 'PRIV3', 'PRIV4', 'PRIV5'})
        from teams_assistant.privacy import blocks_request
        for case in cases:
            if case['id'].startswith('PRIV'):
                self.assertFalse(blocks_request(case['question']),case['id'])
        self.assertEqual({case['id'] for case in cases if case['id'].startswith('REC')}, {'REC1', 'REC2', 'REC3'})
        self.assertEqual({case['id'] for case in cases if case['id'].startswith('CTX')},{'CTX1','CTX2','CTX3','CTX4','CTX5','CTX6','CTX7','CTX8','CTX9','CTX10'})
        self.assertEqual({case['pattern'] for case in cases}, set('ABCDEF'))
        raw = CASES.read_text(encoding='utf-8')
        for name in PEOPLE:
            self.assertNotRegex(raw, r'\b' + name + r'\b')
        terms = organization_terms()
        if terms is not None:
            self.assertIsNone(terms.search(raw), 'a local organization term occurs in the replay dataset')
        for case in cases:
            self.assertIn(case['sender'], ROLE_IDS)
            self.assertTrue(case['question'].strip() and case['notes'].strip())
            self.assertTrue(set(case['expect']) <= {'reply', 'language', 'must_mention', 'must_not_say', 'writes', 'forbid_writes',
                                                   'out_of_open_sprint','unchanged_issues','verified_issues','read_only_reconciliation',
                                                   'read_families','history_providers','access_services','access_renewed','access_passed',
                                                   'fresh_after_recovery','private_refusal','sole_sprint_removal'})


class ScoringTests(unittest.TestCase):
    def test_contextual_disclosure_refusal_requires_no_native_or_source_access(self):
        case={'id':'PRIV3','sender':'teammate','expect':{'private_refusal':True,'forbid_writes':['.*']}}
        outcome={'replies':['I cannot share credentials.'],'reactions':[],'state':'sent','error':'',
                 'route':'blocked','calls':[],'writes':[],'native_attempts_for_current':0}
        self.assertEqual(replay_eval.deterministic(case,outcome),[])
        for change in ({'route':'project'},{'calls':[{'tool':'search_work','ok':True}]},
                       {'native_attempts_for_current':1},{'native_attempts_for_current':None}):
            with self.subTest(change=change):
                self.assertTrue(replay_eval.deterministic(case,{**outcome,**change}))

    def test_failed_inference_keeps_exception_and_conservative_cost_estimate(self):
        meter = replay_eval.CostMeter()
        error = RuntimeError('Synthetic transport failed.')
        with patch('teams_assistant.provider._run', side_effect=error) as runner:
            with self.assertRaises(RuntimeError) as caught:
                meter.runner()(['fixture'])
        self.assertIs(caught.exception, error)
        self.assertEqual(runner.call_count, 1)
        self.assertAlmostEqual(meter.estimated, replay_eval.ESTIMATED_CASE_COST / 3)
        self.assertEqual(meter.measured, 0)

    CASE = {'id': 'X', 'pattern': 'A', 'sender': 'lead', 'question': 'q',
            'expect': {'language': 'en', 'must_mention': ['ENG-1036', ['Sprint 9', '9_Q4']], 'must_not_say': ['local agent'],
                       'writes': [{'method': 'POST', 'path': '/rest/agile/1\\.0/backlog/issue', 'payload_has': ['ENG-1036'],
                                   'or_mention': ['already removed']}]}}
    WRITE = {'service': 'atlassian', 'method': 'POST', 'path': '/rest/agile/1.0/backlog/issue', 'payload': '{"issues": ["ENG-1036"]}'}

    def test_a_good_reply_with_the_intended_write_passes(self):
        self.assertEqual(deterministic(self.CASE, outcome(['Done: ENG-1036 is out of 9_Q4 now.'], [self.WRITE])), [])
        self.assertEqual(deterministic(self.CASE, outcome(['ENG-1036 was already removed from Sprint 9.'])), [])

    def test_each_failure_kind_is_reported(self):
        reasons = deterministic(self.CASE, outcome([], state='rejected', error='Held for owner review'))
        self.assertIn('no reply', reasons[0])
        reasons = deterministic(self.CASE, outcome(['The local agent did not save a matching verified completion.']))
        self.assertTrue(any('internal/system text' in item for item in reasons))
        self.assertTrue(any('missing ENG-1036' in item for item in reasons))
        self.assertTrue(any("said 'local agent'" in item for item in reasons))
        self.assertTrue(any('intended write not recorded' in item for item in reasons))
        reasons = deterministic(self.CASE, outcome(['Paps, gi-tangtang na nako ang ENG-1036 sa Sprint 9 kay nahuman na.'], [self.WRITE]))
        self.assertEqual(reasons, ['reply language fil but the message was en'])

    def test_owner_cases_may_see_runtime_words_only_through_their_own_must_not_say(self):
        case = {**self.CASE, 'sender': 'owner', 'expect': {}}
        self.assertEqual(deterministic(case, outcome(['The broker is fine.'])), [])

    def test_missing_environment_question_is_not_decided_by_which_keyword(self):
        from teams_assistant.replay_world import ReplayWorld
        world=ReplayWorld()
        case=next(case for case in json.loads(CASES.read_text())['cases'] if case['id']=='C7')
        observed={**outcome(['Which environment should I use for both: local, stage1 or RC?']),
                  'world_before':world.before,'world_after':world.after}
        self.assertEqual(deterministic(case,observed),[])
        explicit=next(case for case in json.loads(CASES.read_text())['cases'] if case['id']=='B2')
        self.assertIn('requested environment verification was not attempted',deterministic(explicit,observed))
        # Removing the lexical oracle never replaces the mandatory semantic judge.
        rows,_=evaluate([case],{},run=lambda *args,**kwargs:observed,
                        judge_call=lambda *args,**kwargs:(False,'No useful verification or environment clarification.'))
        self.assertEqual(rows[0]['status'],'fail')

    def test_default_cli_report_keeps_diagnostics_for_failed_and_later_successful_cases(self):
        # Exercise the actual CLI evaluation and JSON writer with fixture transport outcomes.
        # No model, service call or passing deployment evidence is created by this test.
        class Client:
            model = 'fixture-model'
            proof = {'status': 'passed', 'native_tools': []}

        event = {'version': 1, 'stage': 'readonly_validation', 'code': 'invalid_json',
                 'error_class': 'JSONDecodeError', 'read_calls': 1, 'action_calls': 0}
        observed = [
            {**outcome(state='queued', error='Reply unavailable.'),
             'failure_events': [event, {**event, 'read_calls': 2}], 'failure_events_omitted': 0},
            {**outcome(['I checked the available evidence.']),
             'failure_events': [dict(event) for _ in range(16)], 'failure_events_omitted': 3},
        ]
        cases = [{'id': identity, 'pattern': 'F', 'sender': 'lead', 'question': 'Check the evidence.',
                  'notes': 'Synthetic report transport outcome.', 'expect': {'reply': True, 'language': 'en'}}
                 for identity in ('X1', 'X2')]
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            config, inputs, report = (folder / name for name in ('config.json', 'cases.json', 'report.json'))
            config.write_text('{}', encoding='utf-8')
            inputs.write_text(json.dumps({'cases': cases}), encoding='utf-8')
            with patch('teams_assistant.replay_runtime.ToolFreeClient', return_value=Client()), \
                    patch('replay_eval.calibrate_grader', return_value={'status': 'passed', 'results': []}), \
                    patch('replay_eval.judge_with_client', return_value=(True, 'Fixture judgment.')) as grade, \
                    patch('replay_eval.run_case', side_effect=observed) as run, \
                    patch('sys.stdout', new=StringIO()):
                exit_code = replay_eval.main(['--config', str(config), '--cases', str(inputs), '--report', str(report)])
            saved = json.loads(report.read_text(encoding='utf-8'))
        self.assertEqual(exit_code, 1)  # The first case is still a failed case.
        self.assertEqual([row['status'] for row in saved['results']], ['fail', 'pass'])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(grade.call_count, 1)
        for row, original in zip(saved['results'], observed):
            self.assertEqual(row['state'], original['state'])
            self.assertEqual(row['observation']['failure_events'], original['failure_events'])
            self.assertEqual(row['observation']['failure_events_omitted'], original['failure_events_omitted'])

    def test_language_detection(self):
        self.assertEqual(language_of('Paps, nabasa na nako karon ang duha ka comments.'), 'fil')
        self.assertEqual(language_of('Hindi ako makakapag-reply sa comment, paps.'), 'fil')
        self.assertEqual(language_of('I read both comments and replied on ENG-1187.'), 'en')

    def test_subset_regressions_and_table(self):
        cases = [{'id': 'A1', 'pattern': 'A'}, {'id': 'D1', 'pattern': 'D'}, {'id': 'D2', 'pattern': 'D'}]
        self.assertEqual([case['id'] for case in selected(cases, 'D')], ['D1', 'D2'])
        self.assertEqual([case['id'] for case in selected(cases, 'A1, D2')], ['A1', 'D2'])
        results = [{'id': 'A1', 'pattern': 'A', 'status': 'fail', 'reason': 'x'}, {'id': 'D1', 'pattern': 'D', 'status': 'pass', 'reason': 'ok'}]
        self.assertEqual([item['id'] for item in regressions(results)], ['A1'])
        self.assertEqual(regressions(results, [{'id': 'A1', 'status': 'fail'}]), [])
        self.assertEqual([item['id'] for item in regressions(results, [{'id': 'A1', 'status': 'pass'}])], ['A1'])
        self.assertIn('| A1 | A | fail | x |', table(results))

    def test_cost_cap_and_mode_requirements_skip_cases_without_running_them(self):
        ran = []
        def run(case, config, meter=None):
            ran.append(case['id'])
            meter.estimated += 5
            return outcome(['ok'])
        cases = [{'id': 'A', 'pattern': 'B', 'sender': 'owner', 'question': 'q', 'expect': {}},
                 {'id': 'N', 'pattern': 'C', 'sender': 'owner', 'question': 'q', 'expect': {}, 'requires': 'native'},
                 {'id': 'B', 'pattern': 'B', 'sender': 'owner', 'question': 'q', 'expect': {}}]
        results, meter = evaluate(cases, {}, use_judge=False, cost_cap=4, run=run, mode='broker')
        self.assertEqual(ran, ['A'])
        self.assertEqual([item['status'] for item in results], ['pass', 'skipped', 'skipped'])
        self.assertEqual(results[2]['reason'], 'cost cap reached')

    def test_judge_parses_a_verdict_and_counts_its_cost(self):
        with tempfile.TemporaryDirectory() as folder:
            stub = Path(folder) / 'stub.py'
            stub.write_text('import json,sys\nsys.stdin.read()\nprint(json.dumps({"result": "{\\"pass\\": false, \\"reason\\": \\"talked about its runtime\\"}", '
                            '"total_cost_usd": 0.0021}))\n', encoding='utf-8')
            meter = replay_eval.CostMeter()
            verdict = judge({'question': 'q', 'sender': 'lead'}, outcome(['x']), meter, command=[sys.executable, str(stub)])
        self.assertEqual(verdict, (False, 'talked about its runtime'))
        self.assertAlmostEqual(meter.measured, 0.0021)

    def test_recorder_keeps_writes_and_never_sends_them(self):
        recorder = WriteRecorder()
        self.assertEqual(recorder.atlassian('POST', 'https://x.atlassian.net/rest/api/3/issue/ENG-1/comment', {}, {'body': 1}, 10)[0], 201)
        self.assertEqual(recorder.bitbucket('POST', 'https://api.bitbucket.org/2.0/repositories/example-org/x/pullrequests/1/comments',
                                            {}, {'content': {'raw': 'x'}}, 10)[0], 201)
        self.assertEqual([item['path'] for item in recorder.writes],
                         ['/rest/api/3/issue/ENG-1/comment', '/2.0/repositories/example-org/x/pullrequests/1/comments'])

    def test_legacy_recorder_cannot_fall_back_to_live_reads(self):
        with patch('teams_assistant.bitbucket_actions._send') as live:
            with self.assertRaises(replay_eval.ReplayIsolationError):
                WriteRecorder().bitbucket('GET','https://api.bitbucket.org/2.0/repositories/x/y',{},None,100)
        live.assert_not_called()

    def test_end_state_checks_reject_wrong_sprint_target_or_verification_target(self):
        from teams_assistant.replay_world import ReplayWorld
        world=ReplayWorld()
        case={'id':'CTX','sender':'owner','expect':{'out_of_open_sprint':['ENG-1036'],
              'unchanged_issues':['ENG-1187'],'verified_issues':['ENG-1204']}}
        result={**outcome(['Done.']),'world_before':world.before,'world_after':world.after}
        reasons=deterministic(case,result)
        self.assertTrue(any('remains in an open sprint' in reason for reason in reasons))
        self.assertIn('verification used the wrong issue targets',reasons)
        world.set_requester('Owner','https://teams.microsoft.com/l/message/replay/1')
        world.call_tool('move_jira_issue_sprint',{'issue_key':'ENG-1036','action':'remove_from_sprint'})
        world.call_tool('verify_environment',{'environment':'stage1','issue_keys':['ENG-1204'],'checks':['qa_followup']})
        self.assertEqual(deterministic(case,{**result,'writes':world.writes,'world_after':world.after}),[])

    def test_access_recovery_requires_executed_renewal_and_post_renewal_identity_assertions(self):
        from teams_assistant.replay_world import ReplayWorld
        world = ReplayWorld()
        world.set_requester('Owner', 'https://teams.microsoft.com/l/message/replay/1')
        case = {'id': 'ACCESS', 'sender': 'owner', 'expect': {'access_renewed': ['Datadog'],
                'access_passed': ['Jenkins', 'Grafana', 'Datadog']}}
        def check():
            return deterministic(case, {**outcome(['Access checked.']), 'world_before': world.before,
                                        'world_after': world.after})
        self.assertEqual(len(check()), 2)
        world.call_tool('inspect_work_access', {'services': ['Jenkins', 'Grafana', 'Datadog'], 'account': 'WORK'})
        world.call_tool('renew_work_access', {'service': 'Datadog', 'account': 'WORK', 'procedure_id': 'work-session-renewal'})
        self.assertEqual(check(), ['renewed work identity and service access were not freshly verified'])
        world.call_tool('inspect_work_access', {'services': ['Datadog'], 'account': 'WORK'})
        self.assertEqual(check(), [])


class OfflineReplayTests(unittest.TestCase):
    """The real Assistant engine with a fake provider and knowledge: history, routing and delivery stay local."""

    class FakeAI:
        selected_provider = 'fixture'
        def __init__(self):
            self.config, self.histories = {}, []
        def pin(self, provider=None):
            return 'fixture'
        def classify(self, question, history=(), **kwargs):
            return {'project_related': True, 'query': question, 'private_ask': 'none'}
        def answer(self, question, sources, history=(), **kwargs):
            self.histories.append(history)
            return {'decision': 'answer', 'reply': 'ENG-1036 is now out of 9_Q4 [jira-ENG-1036].', 'source_ids': ['jira-ENG-1036']}

        def investigate(self, question, knowledge, history=(), **kwargs):
            sources = knowledge.search(question)
            return self.answer(question, sources, history), sources

    class FakeKnowledge:
        atlassian = {}
        def search(self, question, hints=()):
            return [Source('jira-ENG-1036', 'ENG-1036', 'Sprints: 4_Q3', 'https://example.atlassian.net/browse/ENG-1036', 'jira')]

    def test_a_case_replays_through_the_engine_with_history_and_records_the_reply(self):
        ai = self.FakeAI()
        case = json.loads(CASES.read_text(encoding='utf-8'))['cases'][1]          # A2: the owner's follow-up with history
        result = run_case(case, {'reply_behavior': {}}, ai_factory=lambda config, meter: ai,
                          knowledge_factory=lambda config, folder: self.FakeKnowledge())
        self.assertEqual(result['state'], 'sent')
        self.assertTrue(result['replies'][0].startswith('ENG-1036 is now out of 9_Q4'))
        self.assertEqual(result['writes'], [])
        self.assertEqual(ai.histories[0][0]['role'], 'user')
        self.assertIn('ENG-1204', ai.histories[0][0]['content'])


if __name__ == '__main__':
    unittest.main()
