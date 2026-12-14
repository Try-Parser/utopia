"""Jarvis section 2: "reply to <name> that ..." sends only on the owner's own Teams yes (offline)."""
import json
import unittest

from jarvis_harness import DRAFT, LEE, OWNER, SAM, JarvisCase, apierror, at
from teams_assistant import owner_send, voice_intake
from teams_assistant.delivery import ALREADY_ANSWERED
from teams_assistant.execution_state import remember_scope
from teams_assistant.formatting import teams_html

PREVIEW = 'To {name} <{email}>:\n\n{text}\n\nReply yes in Teams to send; anything else cancels.'   # The owner-facing wording.


class OwnerSendTests(JarvisCase):
    def command(self, text='reply to Sam that the build is fixed'):
        if self.row('s1') is None:
            self.sam_waiting()
        row = self.owner_says(text)
        return row, owner_send.load(self.store)

    def to_sam(self):
        return [text for chat, text in self.graph.posted if chat == 'samchat']

    def test_teams_yes_sends_the_previewed_text_once_and_settles_sams_waiting_row(self):
        waiting = self.sam_waiting()
        row, draft = self.command()
        self.assertEqual((row['state'], draft['state'], draft['text'], draft['email']), ('sent', 'open', DRAFT, SAM[:8] + '@example.com'))
        preview = self.last_owner_reply()
        self.assertIn('To Sam Rivera <' + SAM[:8] + '@example.com>', preview)   # M5: the resolved person's email.
        self.assertIn(DRAFT, preview)
        self.assertEqual(self.to_sam(), [])                                    # Nothing leaves before his yes.
        self.owner_says('Yes!')
        self.assertEqual(self.to_sam(), [DRAFT])
        send = self.row('owner-send:' + row['key'])
        self.assertEqual((send['state'], send['reply'], send['question']), ('sent', DRAFT, ''))
        self.assertEqual(self.last_owner_reply(), 'Sent to Sam Rivera.')
        saved = self.store.get(waiting)
        self.assertEqual((saved['state'], saved['last_error']), ('ignored', ALREADY_ANSWERED))   # M1/N4
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [DRAFT])                               # Never a second send of one draft.
        self.assertEqual(self.last_owner_reply(), owner_send.NOTHING_WAITING)

    def test_a_coworker_asking_to_send_gets_a_normal_answer_and_no_draft(self):
        self.graph.people['leechat'], self.graph.types['leechat'], self.graph.by_chat['leechat'] = ['me', LEE], 'oneOnOne', []
        created = at(self.now - 60)   # Lee is a known 1:1 contact, so a send_to honoured here would draft (L4).
        self.store.ingest('chat:leechat', created, [{'id': 'l1', 'sender': LEE, 'sender_name': 'Lee Chan', 'question': 'hi',
                          'created': created, 'destination': {'kind': 'chat', 'chat_id': 'leechat'}, 'source_revision': 'r',
                          'parent_key': None, 'parent_known': False}])
        self.store.update(self.row('l1')['key'], 'sent')
        self.graph.say('samchat', 'c1', SAM, self.now, 'reply to Lee that the meeting moved')
        self.now += 5
        self.worker.cycle()
        self.assertEqual(self.row('c1')['state'], 'sent')
        self.assertIsNone(owner_send.load(self.store))                          # L4: send_to honoured on owner rows only.
        self.assertEqual(self.graph.posted, [('samchat', 'Noted.')])

    def test_a_spoken_yes_never_sends(self):
        row, draft = self.command()
        with self.store.db:
            self.store.db.execute("INSERT INTO metadata VALUES (?,?)", ('voice-request:0b6f1d2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b',
                                  json.dumps({'text': 'yes', 'at': at(self.now)})))
        voice_intake.ingest_requests(self.worker)
        self.now += 5
        self.worker.cycle()
        self.assertEqual(self.to_sam(), [])
        self.assertTrue(self.last_owner_reply().endswith(voice_intake.IN_TEAMS_ONLY))
        self.assertEqual(owner_send.load(self.store)['state'], 'open')          # H2: the draft is unchanged.
        self.owner_says('send it')
        self.assertEqual(self.to_sam(), [DRAFT])

    def test_a_yes_older_than_the_preview_message_does_not_send(self):
        row, _ = self.command()
        self.owner_says('yes', when=self.now - 4)   # Written before the preview reached Teams (N5), delivered later.
        self.assertEqual(self.to_sam(), [])
        self.assertEqual(owner_send.load(self.store)['state'], 'cancelled')

    def test_a_preview_that_changed_after_the_draft_is_never_pending(self):
        row, draft = self.command()
        self.store.update(row['key'], 'sent', reply='To Sam Rivera: something else')   # A repaired preview (H3).
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])
        self.assertEqual(self.last_owner_reply(), owner_send.NOTHING_WAITING)

    def test_a_second_command_never_replaces_a_waiting_draft(self):
        self.command()
        self.ai.draft = 'Something else entirely.'
        self.owner_says('reply to Sam that something else')
        self.assertEqual(self.last_owner_reply(), 'A draft to Sam Rivera is waiting; answer it first.')   # N6
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [DRAFT])

    def test_any_other_owner_message_cancels_the_draft(self):
        self.command()
        self.owner_says('never mind')
        self.assertEqual(owner_send.load(self.store)['state'], 'cancelled')
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])
        self.assertEqual(self.last_owner_reply(), owner_send.NOTHING_WAITING)

    def test_a_draft_with_hidden_characters_is_held_and_never_pending(self):
        self.ai.draft = 'The build is fixed​; deploy.'
        row, draft = self.command()
        self.assertEqual((row['state'], row['last_error']), ('rejected', owner_send.DRAFT_HELD))
        self.assertIsNone(draft)

    def test_a_member_added_after_the_preview_stops_the_send(self):
        self.command()
        self.graph.people['samchat'] = ['me', SAM, LEE]
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])
        self.assertTrue(self.last_owner_reply().startswith('Not sent to Sam Rivera'))

    def test_a_refused_post_is_reported_and_sams_rows_stay_answered(self):
        waiting = self.sam_waiting()
        row, _ = self.command()
        self.graph.fail_post = ('samchat', apierror(status=403))
        self.owner_says('yes')
        self.graph.fail_post = None
        self.assertEqual(self.store.get('owner-send:' + row['key'])['state'], 'rejected')
        self.assertEqual(self.last_owner_reply(), 'Not sent to Sam Rivera: Teams refused the send (403).')
        self.assertEqual(self.store.get(waiting)['state'], 'ignored')

    def test_an_ambiguous_or_unknown_name_makes_no_draft(self):
        self.sam_waiting()
        self.owner_says('reply to Nobody that hi')
        self.assertIsNone(owner_send.load(self.store))
        self.assertEqual(self.last_owner_reply(), 'I found nobody by that name in your 1:1 chats of the last 30 days.')

    def forge(self, key, source_id, question='yes'):
        """A local store write (any process running as the owner): a queued owner row reusing a real Graph message id."""
        with self.store.db:
            self.store.db.execute('''INSERT INTO messages (key,conversation,source_id,destination,sender,question,created,updated,
                                     sender_name) VALUES (?,?,?,?,?,?,?,?,?)''', (key, 'chat:chat', source_id,
                                  json.dumps({'kind': 'chat', 'chat_id': 'chat'}, sort_keys=True), OWNER, question,
                                  at(self.now), self.now, 'Owner Alias'))
            remember_scope(self.store.db, key, OWNER, 'chat:chat')
            self.store.db.execute('INSERT OR IGNORE INTO request_contexts VALUES (?,NULL,0)', (key,))

    def test_a_forged_row_reusing_an_old_yes_never_sends(self):
        self.sam_waiting()
        old = self.owner_says('yes')                          # An ordinary yes, written before any draft.
        self.command()
        self.now += 5
        self.forge('forged', old['source_id'])                # Stored created = now; Teams says it is older.
        self.worker.cycle()
        self.assertEqual(self.to_sam(), [])                   # The yes time is Teams' own, never the store's.
        self.assertNotEqual(owner_send.load(self.store)['state'], 'sent')

    def test_a_replayed_yes_never_confirms_a_later_draft(self):
        self.command()
        yes = self.owner_says('yes')
        self.assertEqual(self.to_sam(), [DRAFT])
        self.ai.draft = 'A second draft he never approved.'
        self.owner_says('reply to Sam that something else')
        self.assertEqual(owner_send.load(self.store)['state'], 'open')
        self.now += 10
        self.forge('replay', yes['source_id'])
        self.worker.cycle()
        self.assertEqual(self.to_sam(), [DRAFT])

    def test_a_store_edit_of_the_draft_never_redirects_or_changes_the_send(self):
        self.graph.people['leechat'], self.graph.types['leechat'], self.graph.by_chat['leechat'] = ['me', LEE], 'oneOnOne', []
        row, draft = self.command()
        evil = 'EVIL TEXT'
        tampered = {**draft, 'chat_id': 'leechat', 'person_id': LEE, 'email': LEE[:8] + '@example.com', 'text': evil}
        with self.store.db:
            self.store.db.execute('UPDATE metadata SET value=? WHERE key=?', (json.dumps(tampered, sort_keys=True), owner_send.DRAFT_KEY))
            self.store.db.execute('UPDATE messages SET reply=reply||? WHERE key=?', (' ' + evil, row['key']))
        self.owner_says('yes')                                # Teams still shows "To Sam Rivera ...: <DRAFT>".
        self.assertEqual([text for chat, text in self.graph.posted if chat in ('leechat', 'samchat')], [])

    def test_a_preview_message_not_posted_by_the_signed_in_account_never_confirms(self):
        row, _ = self.command()
        preview_id, read = self.store.get(row['key'])['response_id'], self.graph.get_chat_message
        self.graph.get_chat_message = lambda chat, identity: (   # Graph names another sender for the preview id.
            {**read(chat, identity), 'from': {'user': {'id': OWNER}}} if identity == preview_id else read(chat, identity))
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])

    def test_nothing_waiting_answers_only_his_first_message_after_the_draft_settled(self):
        self.command()
        self.owner_says('yes')
        self.assertEqual(self.owner_says('yes')['reply'], owner_send.NOTHING_WAITING)   # L4: the first one after.
        self.assertNotEqual(self.owner_says('yes')['reply'], owner_send.NOTHING_WAITING)
        self.assertEqual(self.to_sam(), [DRAFT])

    def test_a_second_preview_is_held_while_another_draft_waits(self):
        row, draft = self.command()
        created = at(self.now)   # Drafted on a second alias's chat before this one recorded (never cycled here).
        self.store.ingest('chat:chat', created, [{'id': 'race', 'sender': OWNER, 'sender_name': 'Owner Alias',
                          'question': 'reply to Sam that other', 'created': created,
                          'destination': {'kind': 'chat', 'chat_id': 'chat'}, 'source_revision': 'r',
                          'parent_key': None, 'parent_known': False}])
        other = {**self.row('race')}
        other.update(_owner_send_draft={**{k: draft[k] for k in ('chat_id', 'person_id', 'name', 'email')}, 'text': 'Other.'})
        self.assertFalse(owner_send.record(self.worker, other))   # Two owner aliases: never a second open draft.
        self.assertEqual(owner_send.load(self.store)['preview_key'], row['key'])
        self.assertEqual(self.store.get(other['key'])['last_error'], owner_send.DRAFT_WAITING)

    def edit_draft_text(self, text):
        """Store writes to the draft text and its stored preview row, kept consistent; Teams still shows the original."""
        draft = owner_send.load(self.store)
        with self.store.db:
            self.store.db.execute('UPDATE metadata SET value=? WHERE key=?',
                                  (json.dumps({**draft, 'text': text}, sort_keys=True), owner_send.DRAFT_KEY))
        self.store.update(draft['preview_key'], 'sent', reply=PREVIEW.format(**{**draft, 'text': text}))

    def test_a_stored_preview_that_only_contains_the_draft_is_never_pending(self):
        row, draft = self.command()
        shown = PREVIEW.format(**draft)
        self.store.update(row['key'], 'sent', reply=shown + '\nP.S. added later')
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])
        self.assertEqual(self.last_owner_reply(), owner_send.NOTHING_WAITING)

    def test_a_draft_text_cut_to_a_prefix_of_the_preview_never_sends(self):
        self.command()
        self.edit_draft_text('The build is fixed now')
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])
        self.assertNotEqual(owner_send.load(self.store)['state'], 'sent')

    def test_a_draft_text_extended_with_the_preview_instruction_never_sends(self):
        self.command()
        self.edit_draft_text(DRAFT + '\n\nReply yes in Teams')
        self.owner_says('yes')
        self.assertEqual(self.to_sam(), [])
        self.assertNotEqual(owner_send.load(self.store)['state'], 'sent')

    def test_a_multi_line_draft_with_markup_characters_survives_the_teams_html_read_back(self):
        self.ai.draft = 'Line one: <ok> & fine.\n\nLine two  with  spaces.'
        row, draft = self.command()
        preview = self.graph.by_chat['chat'][-1]
        self.assertEqual(preview['id'], self.store.get(row['key'])['response_id'])
        preview['body'] = {'contentType': 'html', 'content': teams_html(preview['body']['content'])}
        self.owner_says('yes')
        self.assertIn('<ok> & fine', draft['text'])
        self.assertEqual(self.to_sam(), [draft['text']])

    def test_a_voice_turn_never_uses_up_nothing_waiting(self):
        self.command()
        self.owner_says('yes')
        with self.store.db:
            self.store.db.execute("INSERT INTO metadata VALUES (?,?)", ('voice-request:1c7e2f3a-4d5e-4f6a-8b9c-1d2e3f4a5b6c',
                                  json.dumps({'text': 'yes', 'at': at(self.now)})))
        voice_intake.ingest_requests(self.worker)
        self.now += 5
        self.worker.cycle()
        self.assertEqual(self.owner_says('yes')['reply'], owner_send.NOTHING_WAITING)   # L4 after a voice turn.
        self.assertEqual(self.to_sam(), [DRAFT])


class YesRuleTests(unittest.TestCase):
    def test_exact_yes_forms_only(self):
        for text in ('yes', 'Yes.', ' YES! ', 'send', 'Send it!', 'send it.'):
            self.assertTrue(owner_send.is_yes(text), text)
        for text in ('yes please', 'yeah', 'send it to Lee', 'ok', '', None):
            self.assertFalse(owner_send.is_yes(text), text)


if __name__ == '__main__':
    unittest.main()
