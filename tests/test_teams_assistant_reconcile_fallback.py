"""A failed read-only reconciliation is answered the tool-free way in the same call; no tool, native run or action."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.answer_result import (FALLBACK_NOTE, RECONCILE_FAILED, AnswerResult, reconcile_failure,
                                           reconcile_or_tool_free)
from teams_assistant.engine import generation_failure
from teams_assistant.grounding import TOOL_FREE
from teams_assistant.provider import BrainUnavailable, LocalAI, ProviderError, ProviderTransportError, SensitiveOutput
import test_teams_assistant_engine as engine_tests   # Module, not the class: its tests must not run twice.
from test_teams_assistant_engine import message
from test_teams_assistant_provider import Registry

DIAGNOSTIC={'version':1,'stage':'readonly_validation','code':'missing_evidence','error_class':'ReadOnlyError'}
CODE=' [code readonly_validation/missing_evidence]'
FALLBACK={'decision':'answer','reply':'Here is what I can say without reading any source.','source_ids':[]}


class ProviderFallbackTests(unittest.TestCase):
    def local_ai(self,fallback):
        ai=LocalAI({'provider':'claude'},registry=Registry(('claude',)))
        ai._execution_context=Mock(return_value={'version':1,'availability':'available','read_only':True,'attempts':[]})
        ai._native_run=Mock(side_effect=AssertionError('The fallback never starts a native run'))
        ai.native_cached_completion=Mock(side_effect=AssertionError('The fallback never restores a native run'))
        ai._read_only_reconcile=Mock(side_effect=reconcile_failure(DIAGNOSTIC))
        ai.answer_without_tools=fallback
        return ai

    def investigate(self,ai):
        return ai.investigate('What changed?',object(),[{'role':'user','content':'Earlier.'}],context=({'role':'user','content':'C'},),
                              learned_context=('lesson',),project_context=('project',),request_id='key',requester=None)

    def test_failed_reconciliation_is_answered_tool_free_with_the_same_inputs(self):
        fallback=Mock(return_value=AnswerResult((FALLBACK,[]),provider='claude'))
        ai=self.local_ai(fallback)
        calls=[]
        original=LocalAI.investigate
        def spy(self,*args,**kwargs):
            calls.append(args[0]);return original(self,*args,**kwargs)
        with patch.object(LocalAI,'investigate',spy):
            result=self.investigate(ai)
        self.assertEqual(tuple(result),(FALLBACK,[]))
        self.assertTrue(result.tool_free);self.assertFalse(result.native)
        self.assertEqual(result.note,FALLBACK_NOTE+CODE)
        fallback.assert_called_once_with('What changed?',[{'role':'user','content':'Earlier.'}],context=({'role':'user','content':'C'},),
                                         learned_context=('lesson',),project_context=('project',))
        self.assertEqual(calls,['What changed?'])   # Investigate is not re-entered.
        ai._native_run.assert_not_called();ai.native_cached_completion.assert_not_called()

    def test_both_failing_raise_the_original_failure_and_retry_as_before(self):
        for fallback in (Mock(side_effect=ProviderError('Provider did not return a structured response.')),
                         Mock(return_value=({'kind':'tool','tool':'edit_work_file'},[])),
                         Mock(return_value=({'decision':'answer','reply':'  '},[]))):
            with self.subTest(fallback=fallback):
                ai=self.local_ai(fallback)
                with self.assertRaises(ProviderError) as caught:self.investigate(ai)
                self.assertEqual(str(caught.exception),RECONCILE_FAILED)
                state,reason=generation_failure(caught.exception,None)
                self.assertEqual(state,'queued');self.assertTrue(reason.endswith(CODE))
                fallback.assert_called_once()

    def test_only_a_marked_reconciliation_failure_falls_back(self):
        unmarked=ProviderError('Trusted requester identity is unavailable.')   # Raised before reconciliation starts.
        for error in (unmarked,BrainUnavailable('Read-only reconciliation waits for the configured run budget.'),
                      SensitiveOutput('Drafted reply contained possible credentials.')):
            error.reconcile_failed=error is not unmarked
            with self.subTest(error=type(error).__name__):
                fallback=Mock(return_value=AnswerResult((FALLBACK,[])))
                with self.assertRaises(type(error)):reconcile_or_tool_free(Mock(answer_without_tools=fallback),Mock(side_effect=error),'q',())
                fallback.assert_not_called()

    def test_withheld_credential_material_never_falls_back(self):
        for code in ('protected_arguments','protected_final','protected_result'):
            with self.subTest(code=code):
                failure=reconcile_failure({**DIAGNOSTIC,'code':code})
                fallback=Mock(return_value=AnswerResult((FALLBACK,[])))
                with self.assertRaises(ProviderError) as caught:
                    reconcile_or_tool_free(Mock(answer_without_tools=fallback),Mock(side_effect=failure),'q',())
                self.assertIs(caught.exception,failure);fallback.assert_not_called()

    def test_a_transport_failure_never_falls_back(self):
        failure=ProviderTransportError('transport_cleanup',cleanup_complete=False)
        failure.reconcile_failed=True   # As provider.py marks every ProviderError raised during reconciliation.
        fallback=Mock(return_value=AnswerResult((FALLBACK,[])))
        with self.assertRaises(ProviderTransportError):
            reconcile_or_tool_free(Mock(answer_without_tools=fallback),Mock(side_effect=failure),'q',())
        fallback.assert_not_called()

    def test_credential_output_from_the_fallback_is_never_hidden(self):
        ai=self.local_ai(Mock(side_effect=SensitiveOutput('Drafted reply contained possible credentials.')))
        with self.assertRaises(SensitiveOutput):self.investigate(ai)


class EngineFallbackTests(unittest.TestCase):
    setUp=engine_tests.AssistantTests.setUp

    def row(self):return dict(self.store.db.execute('SELECT * FROM messages').fetchone())

    def wire(self,fallback,safe=True):
        self.reviewed=[]
        def review(question,reply,history,context=(),evidence=None):
            self.reviewed.append((reply,evidence));return {'safe':safe,'grounded':True,'unsupported':[]}
        self.ai.review_reply_privacy=review
        self.ai.answer_without_tools=fallback
        failing=Mock(side_effect=reconcile_failure(DIAGNOSTIC))
        self.ai.investigate=lambda q,knowledge,history=(),**inputs:reconcile_or_tool_free(
            self.ai,failing,q,history,**{key:inputs[key] for key in ('images','context','learned_context') if key in inputs})

    def test_fallback_reply_is_reviewed_and_delivered(self):
        self.wire(Mock(return_value=AnswerResult((FALLBACK,[]),provider='fixture')))
        self.graph.incoming=[message()];self.worker.cycle()
        self.assertEqual(self.row()['state'],'sent');self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.reviewed,[(FALLBACK['reply'],[dict(TOOL_FREE)])])   # Privacy review, judged as tool-free.
        self.assertTrue(self.row()['last_error'].startswith('Tool-free fallback'))
        self.assertTrue(self.row()['last_error'].endswith(CODE))

    def test_privacy_review_still_holds_an_unsafe_fallback_reply(self):
        self.wire(Mock(return_value=AnswerResult((FALLBACK,[]),provider='fixture')),safe=False)
        self.graph.incoming=[message()];self.worker.cycle()
        self.assertEqual(self.graph.sent,[]);self.assertEqual(len(self.reviewed),1)
        self.assertNotEqual(self.row()['state'],'sent')

    def test_both_failing_leave_the_row_queued_for_retry(self):
        self.wire(Mock(side_effect=ProviderError('Provider did not return a structured response.')))
        self.graph.incoming=[message()];self.worker.cycle()
        row=self.row()
        self.assertEqual(self.graph.sent,[]);self.assertEqual(row['state'],'queued')
        self.assertEqual(row['last_error'],f'Reply generation unavailable ({RECONCILE_FAILED}); retry scheduled{CODE}')


if __name__=='__main__':
    unittest.main()
