"""A generation failure keeps its fixed stage/code enum in last_error; never exception text or model output."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import REPEATED_FAILURE_LIMIT, generation_failure
from teams_assistant.provider import ProviderError
import test_teams_assistant_engine as engine_tests   # Module, not the class: its tests must not run twice.
from test_teams_assistant_engine import message

QUESTION='What changed in PROJ-12?'
READ_ONLY='Read-only reconciliation could not produce a checked reply.'


def diagnostic(code,stage='readonly_validation'):
    return {'version':1,'stage':stage,'code':code,'error_class':'ReadOnlyError'}


class FailureCodeTests(unittest.TestCase):
    def test_reason_keeps_the_fixed_code_and_no_question_text(self):
        state,reason=generation_failure(ProviderError(READ_ONLY,diagnostic=diagnostic('missing_evidence')),None)
        self.assertEqual(state,'queued')
        self.assertEqual(reason,f'Reply generation unavailable ({READ_ONLY}); retry scheduled [code readonly_validation/missing_evidence]')

    def test_invalid_or_free_text_diagnostic_is_never_stored(self):
        error=ProviderError(READ_ONLY);error.diagnostic={'version':1,'stage':'readonly_validation','code':QUESTION,'error_class':'X'}
        self.assertNotIn('[code',generation_failure(error,None)[1])
        self.assertNotIn('[code',generation_failure(ProviderError(READ_ONLY),None)[1])

    def test_a_changing_code_still_reaches_the_repeat_limit(self):
        previous,states=None,[]
        for code in ('missing_evidence','unknown_evidence','invalid_source_semantics','forbidden_tool'):
            state,previous=generation_failure(ProviderError(READ_ONLY,diagnostic=diagnostic(code)),previous)
            states.append(state)
        self.assertEqual(states,['queued']*(REPEATED_FAILURE_LIMIT-1)+['rejected'])
        self.assertTrue(previous.endswith('[code readonly_validation/forbidden_tool]'))

    def test_end_to_end_failure_stores_code_without_message_content(self):
        tests=engine_tests.AssistantTests('setUp');tests.setUp()
        def fail(*args,**kwargs):raise ProviderError(READ_ONLY,diagnostic=diagnostic('missing_evidence'))
        tests.ai.answer=fail;tests.graph.incoming=[message()];tests.worker.cycle()
        error=dict(tests.store.db.execute('SELECT last_error FROM messages').fetchone())['last_error']
        tests.doCleanups()
        self.assertTrue(error.endswith('[code readonly_validation/missing_evidence]'))
        self.assertNotIn(QUESTION,error);self.assertNotIn('PROJ-12',error)


if __name__=='__main__':
    unittest.main()
