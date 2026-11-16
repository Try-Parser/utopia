"""Durable progress messages, notification intake and final answer recovery."""
from concurrent.futures import TimeoutError
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import Assistant,progress_eligible,utc,natural_acknowledgement
from teams_assistant.graph import ApiError
from teams_assistant.state import Store
import test_teams_assistant_engine as fixtures

PROGRESS='Let me check that for you.'


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=1000;self.graph=fixtures.FakeGraph();self.ai=fixtures.FakeAI()
        self.store=Store(Path(self.temp.name)/'delivery.sqlite',clock=lambda:self.now);self.addCleanup(self.store.close)
        self.config={'tenant_id':fixtures.TENANT,'send_mode':'auto','pause_on_manual_reply':True,
                     'reply_behavior':{'acknowledgement_mode':'fixed'}}
        self.worker=Assistant(self.config,self.graph,fixtures.FakeKnowledge(),self.ai,self.store,clock=lambda:self.now)
        self.worker.initialize();self.now=1100
        self.graph.incoming=[fixtures.message()]

    def test_acknowledgement_is_configurable_or_disabled_without_changing_final_delivery(self):
        for enabled in (False,True):
            config={**self.config,'reply_behavior':{'acknowledgement':enabled,'acknowledgement_text':'Checking the ticket now.'}}
            worker=Assistant(config,self.graph,fixtures.FakeKnowledge(),self.ai,self.store,clock=lambda:self.now)
            worker.initialize()
            row=self.queued();worker._send_progress(row,json.loads(row['destination']),lambda:False)
            if enabled:
                self.assertEqual(self.graph.sent[-1][1],'Checking the ticket now.')
            else:self.assertEqual(self.graph.sent,[])

    def test_new_acknowledgement_delay_overrides_retained_legacy_delay(self):
        config={**self.config,'progress_delay_seconds':8,'reply_behavior':{'acknowledgement_delay':2}}
        def wait(future,seconds):
            self.assertEqual(seconds,2)
            return future.result()
        worker=Assistant(config,self.graph,fixtures.FakeKnowledge(),self.ai,self.store,clock=lambda:self.now,wait_for=wait)
        worker.initialize();worker.cycle()
        self.assertEqual(len(self.graph.sent),1)

    def test_new_scope_settings_suppress_retained_progress_before_post(self):
        row=self.queued()
        self.graph.get_chat=lambda identity:{'id':identity,'chatType':'oneOnOne'}
        config={**self.config,'reply_behavior':{'direct_messages':False,'acknowledgement_mode':'fixed'}}
        worker=Assistant(config,self.graph,fixtures.FakeKnowledge(),self.ai,self.store,clock=lambda:self.now)
        worker.initialize();worker._send_progress(row,json.loads(row['destination']),lambda:False)
        self.assertEqual(self.graph.sent,[])
        self.assertEqual(self.store.get(row['key'])['state'],'ignored')
        self.assertEqual(self.store.progress_get(row['key'])['state'],'rejected')

    def test_natural_acknowledgement_uses_safe_suggestion_once_without_scripted_fallback(self):
        config={**self.config,'reply_behavior':{'acknowledgement_mode':'natural'}}
        worker=Assistant(config,self.graph,fixtures.FakeKnowledge(),self.ai,self.store,clock=lambda:self.now)
        worker.initialize()
        suggestion="I'll trace the ticket details."
        for number in range(3):
            self.graph.incoming=[fixtures.message('natural-'+str(number),when=1010+number)]
            worker.poll_chats();row=self.store.pending()[0]
            worker._send_progress(row,json.loads(row['destination']),lambda:False,suggestion)
            self.store.update(row['key'],'ignored')
        replies=[text for _,text in self.graph.sent]
        self.assertEqual(replies[0],suggestion)
        self.assertEqual(replies,[suggestion])
        self.assertNotIn(PROGRESS,replies)
        self.assertEqual(self.ai.classifications,0);self.assertEqual(self.ai.calls,0)

    def queued(self):
        self.worker.poll_chats();return self.store.pending()[0]

    def progress(self):
        row=self.queued();destination=json.loads(row['destination'])
        self.worker._send_progress(row,destination,lambda:False)
        return row

    def test_acknowledgement_and_final_both_quote_the_incoming_question(self):
        row=self.progress();self.worker.process()
        self.assertEqual(len(self.graph.quoted),2)
        self.assertEqual([item[:2] for item in self.graph.quoted],
                         [('chat',row['source_id']),('chat',row['source_id'])])
        self.assertEqual(self.graph.quoted[0][2],PROGRESS)
        self.assertEqual(self.store.counts(),{'sent':1})

    def test_slow_answer_acknowledges_once_then_final_and_keeps_history_clean(self):
        entered=threading.Event();release=threading.Event();self.addCleanup(release.set)
        original=self.ai.answer
        def answer(*args,**kwargs):
            entered.set()
            if not release.wait(2):raise RuntimeError('Fixture not released')
            return original(*args,**kwargs)
        self.ai.answer=answer
        def wait(future,seconds):
            self.assertTrue(entered.wait(1));raise TimeoutError()
        self.worker.wait_for=wait
        send=self.graph.send_chat
        def deliver(chat,text):
            result=send(chat,text)
            if text==PROGRESS:release.set()
            return result
        self.graph.send_chat=deliver
        self.worker.cycle();self.worker.cycle()
        self.assertEqual([text for _,text in self.graph.sent][0],PROGRESS)
        self.assertEqual(len(self.graph.sent),2);self.assertEqual(self.store.counts(),{'sent':1})
        self.assertEqual(len(self.store.history('chat:chat','colleague')),2)
        self.assertNotIn(PROGRESS,repr(self.store.history('chat:chat','colleague')))

    def test_ready_answer_suppresses_late_progress(self):
        row=self.queued()
        self.worker._send_progress(row,json.loads(row['destination']),lambda:True)
        self.worker.process();self.assertEqual(len(self.graph.sent),1)
        self.assertIsNone(self.store.progress_get(row['key']))

    def test_own_acknowledgement_is_not_a_manual_takeover(self):
        row=self.progress();self.worker.process()
        self.assertEqual(self.store.counts(),{'sent':1});self.assertEqual(len(self.graph.sent),2)
        self.assertEqual(self.store.progress_get(row['key'])['state'],'sent')

    def test_model_retry_does_not_send_another_acknowledgement(self):
        row=self.progress();self.ai.fail=True;self.worker.process()
        self.now+=120;self.ai.fail=False;self.worker.initialize();self.worker.process()
        self.assertEqual(sum(text==PROGRESS for _,text in self.graph.sent),1)
        self.assertEqual(self.store.counts(),{'sent':1})

    def test_manual_reply_after_acknowledgement_suppresses_final(self):
        self.progress();self.graph.incoming.append(fixtures.message('manual','me',1110,'I will handle this.'))
        self.worker.process();self.assertEqual(len(self.graph.sent),1)
        self.assertEqual(self.store.counts(),{'ignored':1})

    def test_changed_membership_blocks_progress_and_final(self):
        row=self.queued();self.graph.external=True
        self.worker._send_progress(row,json.loads(row['destination']),lambda:False)
        self.assertEqual(self.graph.sent,[]);self.assertEqual(self.store.counts(),{'rejected':1})

    def test_matching_owner_text_does_not_prove_uncertain_acknowledgement_sent(self):
        self.graph.fail_send=ApiError('Timeout',uncertain=True);row=self.progress()
        self.assertEqual(self.store.progress_get(row['key'])['state'],'uncertain')
        self.graph.incoming.append(fixtures.message('accepted-ack','me',1100,PROGRESS))
        self.graph.fail_send=None;self.worker.process()
        self.assertEqual(len(self.graph.sent),1);self.assertEqual(self.store.counts(),{'prepared':1})
        self.assertEqual(self.store.progress_get(row['key'])['state'],'uncertain')
        self.assertIsNone(self.store.progress_get(row['key'])['response_id'])
        self.assertNotIn('accepted-ack',self.store.sent_ids(row['conversation']))

    def test_manual_identical_acknowledgement_never_bypasses_takeover(self):
        self.graph.fail_send=ApiError('Unknown POST outcome',uncertain=True);row=self.progress()
        self.graph.incoming.append(fixtures.message('owner-manual','me',1110,PROGRESS))
        self.graph.fail_send=None;self.worker.process();self.now+=121;self.worker.process()
        self.assertEqual(len(self.graph.sent),1)
        self.assertIsNone(self.store.progress_get(row['key'])['response_id'])
        self.assertNotIn('owner-manual',self.store.sent_ids(row['conversation']))
        self.assertEqual(self.store.counts(),{'prepared':1})

    def test_old_known_acknowledgement_never_identifies_a_new_unknown_post(self):
        first=self.progress();self.worker.process()
        old_id=self.store.progress_get(first['key'])['response_id']
        self.now=1200;self.graph.incoming.append(fixtures.message('second-question',when=1150))
        self.graph.fail_send=ApiError('Unknown POST outcome',uncertain=True);second=self.progress()
        self.graph.fail_send=None;self.worker.process()
        self.assertEqual(self.store.progress_get(first['key'])['response_id'],old_id)
        self.assertIsNone(self.store.progress_get(second['key'])['response_id'])
        self.assertEqual(self.store.progress_get(second['key'])['state'],'uncertain')
        self.assertEqual(self.store.get(second['key'])['state'],'prepared')
        self.assertEqual(len(self.graph.sent),3)

    def test_unknown_acknowledgement_is_not_blindly_resent(self):
        self.graph.fail_send=ApiError('Timeout',uncertain=True);row=self.progress()
        self.graph.fail_send=None;self.worker.process();self.now+=121;self.worker.process()
        self.assertEqual(len(self.graph.sent),1);self.assertEqual(self.store.counts(),{'prepared':1})
        self.assertEqual(self.store.progress_get(row['key'])['state'],'uncertain')

    def test_restart_recovers_interrupted_progress_post(self):
        row=self.queued();self.store.progress_prepare(row,PROGRESS)
        self.store.progress_update(row['key'],'sending',sending_at=1100)
        self.worker.initialize()
        self.assertEqual(self.store.progress_get(row['key'])['state'],'uncertain')

    def test_definite_progress_failure_is_optional_and_final_can_send(self):
        self.graph.fail_send=ApiError('Throttled',status=429,retry_after=90);row=self.progress()
        self.assertEqual(self.store.progress_get(row['key'])['state'],'cancelled')
        self.graph.fail_send=None;self.worker.process()
        self.assertEqual(self.store.counts(),{'sent':1});self.assertEqual(len(self.graph.sent),2)

    def test_event_intake_reuses_dedup_without_advancing_scan_cursor(self):
        self.graph.get_chat=lambda chat:{'id':chat,'chatType':'oneOnOne'}
        self.graph.get_chat_message=lambda chat,identity:fixtures.message(identity)
        before=self.store.cursor('chat:chat')
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'event')
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'event')
        self.assertEqual(self.store.counts(),{'queued':1});self.assertEqual(self.store.cursor('chat:chat'),before)
        self.worker.process();self.assertEqual(self.store.counts(),{'sent':1})

    def test_event_group_requires_real_mention_and_fresh_membership(self):
        self.graph.get_chat=lambda chat:{'id':chat,'chatType':'group'}
        self.graph.get_chat_message=lambda chat,identity:fixtures.message(identity)
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'event')
        self.assertEqual(self.store.counts(),{})
        self.graph.get_chat_message=lambda chat,identity:fixtures.message(identity,mentions=[{'mentioned':{'user':{'id':'me'}}}])
        self.graph.external=True
        self.worker.accept_event({'kind':'chat','chat_id':'chat'},'event')
        self.assertEqual(self.store.counts(),{})

    def test_event_message_identity_mismatch_is_rejected(self):
        self.graph.get_chat=lambda chat:{'id':chat,'chatType':'oneOnOne'}
        self.graph.get_chat_message=lambda chat,identity:fixtures.message('different')
        with self.assertRaises(ValueError):self.worker.accept_event({'kind':'chat','chat_id':'chat'},'event')
        self.assertEqual(self.store.counts(),{})

    def test_progress_eligibility_contract(self):
        raw=(Path(__file__).resolve().parents[1]/'apps/teams-assistant/progress.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'f274bac1c8b14e5f428b7e76f0c30ee3a9d29e7026cef8db7c9d048e0e6239d8')
        data=json.loads(raw);self.assertEqual(data['version'],3)
        for case in data['cases']:
            with self.subTest(question=case['question']):self.assertEqual(progress_eligible(case['question'],case['verdict'],case['auto']),case['eligible'])


if __name__=='__main__':unittest.main()
