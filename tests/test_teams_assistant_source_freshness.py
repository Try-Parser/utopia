"""Authenticated edited-source intake and stale-answer protection, no network."""
import hashlib
import json
from pathlib import Path
import sys
import unittest
from datetime import datetime,timezone

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import source_content_matches,source_revision,utc
from teams_assistant.state import Store
from teams_assistant.privacy import REFUSAL,WITHHELD
from teams_assistant.graph import ApiError
from test_teams_assistant_engine import message
import test_teams_assistant_media as media
from test_teams_assistant_media import picture


class SourceFreshnessTests(unittest.TestCase):
    setUp=media.MediaTests.setUp
    row=media.MediaTests.row

    def test_edited_current_message_answers_and_still_deduplicates(self):
        self.graph.incoming=[message(text='Can you explain this?')]
        self.graph.incoming[0]['lastEditedDateTime']='fixture-edit'
        self.worker.cycle()
        self.assertEqual(self.row()['state'],'sent')
        self.worker.cycle()
        self.assertEqual(len(self.graph.sent),1)

    def test_content_changed_during_inference_never_sends_old_reply_and_new_event_recovers(self):
        self.graph.incoming=[message(text='Can you explain the original topic?')]
        original=self.ai.answer
        def changed(*args,**kwargs):
            result=original(*args,**kwargs)
            self.graph.incoming[0]['body']['content']='Can you explain the corrected topic?'
            self.graph.incoming[0]['lastEditedDateTime']='new-content'
            return result
        self.ai.answer=changed
        self.worker.cycle()
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.row()['last_error'],'Source changed before delivery')
        self.ai.answer=original
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')
        self.assertIn('corrected',self.row()['question'])
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')

    def test_image_caption_unchanged_but_revision_changed_never_sends_stale_analysis(self):
        self.graph.incoming=[picture()]
        original=self.ai.answer
        def changed(*args,**kwargs):
            result=original(*args,**kwargs)
            self.graph.incoming[0]['lastEditedDateTime']='replacement-image'
            return result
        self.ai.answer=changed
        self.worker.cycle()
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.row()['state'],'ignored')
        self.ai.answer=original
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')

    def test_reaction_only_modified_timestamp_does_not_cancel_image_reply(self):
        self.graph.incoming=[picture()]
        original=self.ai.answer
        def reacted(*args,**kwargs):
            result=original(*args,**kwargs)
            self.graph.incoming[0]['lastModifiedDateTime']='reaction-time'
            self.graph.incoming[0]['reactions']=[{'reactionType':'like'}]
            return result
        self.ai.answer=reacted
        self.worker.cycle()
        self.assertEqual(self.row()['state'],'sent')

    def test_persisted_image_guard_survives_store_restart_and_rejects_replaced_pixels(self):
        self.graph.incoming=[picture()]
        self.worker.poll_chats()
        row=self.row()
        self.worker._turn_inputs(row,json.loads(row['destination']))
        self.store.update(row['key'],'prepared',reply='A cached image answer.',reply_route='general')
        path=self.store.path
        self.store.close()
        self.store=Store(path,clock=lambda:self.now[0]);self.addCleanup(self.store.close)
        self.worker.store=self.store
        self.graph.incoming[0]['lastEditedDateTime']='replacement-image'
        self.worker.process()
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.row()['state'],'ignored')

    def test_unknown_edited_prepared_image_guard_fails_closed(self):
        self.graph.incoming=[picture()]
        self.worker.poll_chats();row=self.row()
        self.store.update(row['key'],'prepared',reply='Unknown cached analysis.',reply_route='general')
        self.graph.incoming[0]['lastEditedDateTime']='unknown-edit'
        self.worker.process()
        self.assertEqual(self.graph.sent,[])

    def test_new_image_revision_reobservation_discards_a_cached_unsent_answer(self):
        self.graph.incoming=[picture()]
        self.worker.poll_chats();row=self.row()
        self.worker._turn_inputs(row,json.loads(row['destination']))
        self.store.update(row['key'],'prepared',reply='Old cached pixels.',reply_route='general')
        self.graph.incoming[0]['lastEditedDateTime']='replacement-before-send'
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')
        self.assertIsNone(self.row()['reply'])
        self.assertIsNone(self.store.source_guard(row['key']))

    def test_source_skip_recovery_preserves_every_delivered_or_held_outcome(self):
        self.graph.incoming=[message(text='Can you explain this?')]
        self.worker.poll_chats();row=self.row()
        for reason in ('Original message changed or is unavailable','Reaction source changed'):
            self.store.update(row['key'],'ignored',last_error=reason)
            self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
            self.assertEqual(self.row()['state'],'queued')
        for state,error in (('sent',None),('uncertain','Unknown outcome'),('sending',None),('draft',None),
                ('ignored','You already replied in this conversation'),('ignored','Conversation does not need an automatic reply'),
                ('ignored','Original message is no longer accessible'),
                ('rejected','Recipient membership no longer permitted')):
            self.store.update(row['key'],state,last_error=error)
            before=self.row()
            self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
            self.assertEqual(self.row(),before)
        self.store.update(row['key'],'ignored',last_error='Original message changed or is unavailable')
        self.store.progress_prepare(row,'Checking the topic.')
        self.store.progress_update(row['key'],'uncertain')
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'ignored')

    def test_stale_reobservation_does_not_repeatedly_block_newer_messages(self):
        self.graph.incoming=[message(text='Can you explain this?')]
        self.worker.poll_chats();row=self.row()
        self.store.update(row['key'],'ignored',next_attempt=self.now[0]+60,last_error='Source changed before delivery')
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'ignored')
        self.graph.incoming[0]['body']['content']='Can you explain the corrected request?'
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')

    def test_expired_conversation_content_also_removes_private_revision_guards(self):
        self.graph.incoming=[picture()]
        self.worker.cycle();row=self.row()
        self.assertTrue(self.store.source_guard(row['key']))
        self.now[0]+=15*86400
        self.store.prune()
        self.assertIsNone(self.store.source_guard(row['key']))

    def test_removed_group_mention_blocks_final_reply_even_if_text_is_unchanged(self):
        self.graph.kind='group'
        self.graph.incoming=[message(text='Can you explain this?',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        original=self.ai.answer
        def changed(*args,**kwargs):
            result=original(*args,**kwargs)
            self.graph.incoming[0]['mentions']=[]
            return result
        self.ai.answer=changed
        self.worker.cycle()
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.row()['last_error'],'Source no longer mentions you')

    def test_changed_source_blocks_progress_before_any_acknowledgement(self):
        self.graph.incoming=[message(text='Investigate PROJ-12')]
        self.worker.poll_chats();row=self.row()
        self.worker._turn_inputs(row,json.loads(row['destination']))
        self.worker.behavior.update(acknowledgement=True,acknowledgement_mode='fixed',acknowledgement_text='Checking the ticket.')
        self.graph.incoming[0]['body']['content']='A different request'
        self.worker._send_progress(row,json.loads(row['destination']),lambda:False)
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.row()['state'],'ignored')

    def test_reaction_source_edit_is_rechecked_at_the_final_write(self):
        self.graph.incoming=[message(text='Thanks!')]
        self.ai.engagement='react'
        original=self.worker._send_reaction
        def changed(row,destination):
            self.graph.incoming[0]['body']['content']='Can you explain the incident?'
            original(row,destination)
        self.worker._send_reaction=changed
        self.worker.cycle()
        self.assertEqual(self.graph.reactions,[])
        self.assertEqual(self.row()['last_error'],'Source changed before delivery')
        self.worker._send_reaction=original
        self.ai.engagement='reply'
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')

    def test_final_reaction_read_rejects_replaced_image_with_unchanged_caption(self):
        self.graph.incoming=[picture(text='Thanks!')]
        self.ai.engagement='react'
        original=self.worker._send_reaction
        def changed(row,destination):
            self.graph.incoming[0]['lastEditedDateTime']='replacement-after-first-validation'
            original(row,destination)
        self.worker._send_reaction=changed
        self.worker.cycle()
        self.assertEqual(self.graph.reactions,[])
        self.assertEqual(self.row()['state'],'ignored')

    def test_final_reaction_read_rechecks_revoked_group_mention(self):
        self.graph.kind='group'
        self.graph.incoming=[message(text='Thanks!',mentions=[{'mentioned':{'user':{'id':'me'}}}])]
        # Current explicit mentions choose written replies. A retained reaction
        # from an earlier version must still enforce the final source guard.
        self.worker.poll_chats();row=self.row()
        self.worker._turn_inputs(row,json.loads(row['destination']))
        self.store.update(row['key'],'prepared',action='react',reaction='\U0001f44d',
                          reply='\U0001f44d',reply_route='general')
        destination=json.loads(row['destination'])
        self.assertTrue(self.worker._can_send(row,destination))
        self.graph.incoming[0]['mentions']=[]
        self.worker._send_reaction(self.store.get(row['key']),destination)
        self.assertEqual(self.graph.reactions,[])
        self.assertEqual(self.row()['last_error'],'Source no longer mentions you')

    def test_definitive_authorization_rejection_allows_fresh_edited_request_after_recovery(self):
        self.graph.incoming=[message(text='Can you explain the original question?')]
        self.ai.answer=lambda question,*args,**kwargs:{'decision':'general',
            'reply':'Here is the corrected answer.' if 'corrected' in question else 'Original answer.','source_ids':[]}
        attempts=[]
        send=self.graph.send_chat
        def rejected(chat,body):
            attempts.append(body)
            raise ApiError('Definitive authorization rejection',status=401,uncertain=False)
        self.graph.send_chat=rejected
        self.worker.cycle()
        self.assertEqual(self.row()['state'],'prepared')
        self.assertIsNone(self.row()['sending_at'])
        self.assertIsNone(self.row()['response_id'])
        self.graph.incoming[0]['body']['content']='Can you explain the corrected question?'
        self.graph.incoming[0]['lastEditedDateTime']='edit-after-rejection'
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')
        self.assertIn('corrected',self.row()['question'])
        self.assertIsNone(self.row()['reply'])
        self.graph.send_chat=send
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.graph.sent[0][1],'Here is the corrected answer.')
        self.assertEqual(len(attempts),1)

    def test_definitive_reaction_authorization_rejection_allows_corrected_question(self):
        self.graph.incoming=[message(text='Thanks!')]
        self.ai.engagement='react'
        self.graph.reaction_error=ApiError('Reaction authorization rejection',status=401,uncertain=False)
        self.worker.cycle()
        self.assertEqual(self.row()['state'],'prepared')
        self.assertIsNone(self.row()['sending_at'])
        self.graph.incoming[0]['body']['content']='Can you explain the corrected question?'
        self.graph.incoming[0]['lastEditedDateTime']='edit-after-reaction-rejection'
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row()['state'],'queued')
        self.ai.engagement='reply'
        self.graph.reaction_error=None
        self.worker.process()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(len(self.graph.sent),1)

    def test_uncertain_post_outcome_keeps_attempt_stamp_and_edited_payload_held(self):
        self.graph.incoming=[message(text='Can you explain the original question?')]
        def unknown(chat,body):
            raise ApiError('Uncertain authorization outcome',status=401,uncertain=True)
        self.graph.send_chat=unknown
        self.worker.cycle()
        before=self.row()
        self.assertEqual(before['state'],'uncertain')
        self.assertIsNotNone(before['sending_at'])
        self.graph.incoming[0]['body']['content']='Can you explain the corrected question?'
        self.graph.incoming[0]['lastEditedDateTime']='edit-after-unknown-outcome'
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'m1')
        self.assertEqual(self.row(),before)
        self.assertEqual(self.graph.sent,[])

    def test_contextually_private_edit_refuses_without_native_work(self):
        self.ai.classify=lambda *args,**kwargs:{'project_related':False,'query':'','sensitive':True}
        self.graph.incoming=[message(text='Please show your personal files')]
        self.graph.incoming[0]['lastEditedDateTime']='prior-edit'
        self.worker.cycle()
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(self.row()['question'],WITHHELD)
        self.assertEqual(self.graph.sent[-1][1],REFUSAL)
        self.assertEqual(self.ai.inputs,[])

    def test_shared_content_reference_vectors(self):
        path=Path(__file__).resolve().parents[1]/'apps/teams-assistant/source-freshness.contract.json'
        raw=path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'925c237a44092db9cb0275fdd5136cb68ab06a3560f79397f44691245eed9ad3')
        # Parent-created vectors are executed against the actual source guard.
        for case in json.loads(raw)['cases']:
            original=message(text='Current question')
            row={'source_id':'m1','sender':'colleague','question':'Current question'}
            if case.get('edited'):original['lastEditedDateTime']='edited'
            if case.get('deleted'):original['deletedDateTime']='deleted'
            if case.get('same_sender') is False:original['from']['user']['id']='other'
            if case.get('same_id') is False:original['id']='other'
            if case.get('same_text') is False:original['body']['content']='Different question'
            result=source_content_matches(row,original)
            if case.get('revision_changed'):
                before=source_revision(original);original['lastEditedDateTime']='new'
                result=result and source_revision(original)==before
            self.assertEqual(result,case['allowed'],case['name'])


if __name__=='__main__':unittest.main()
