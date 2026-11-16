"""Additive metadata upgrade and durable, sender-isolated conversational memory."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.state import Store, StateError
from teams_assistant.privacy import WITHHELD
from teams_assistant.resource_limits import RETENTION_MAINTENANCE_SECONDS, SENT_ID_CANDIDATES


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'delivery.sqlite'
        self.store=Store(self.path);self.addCleanup(lambda:self.store.close())

    def record(self,number,sender='same',conversation='chat:a',question=None):
        record={'id':str(number),'sender':sender,'sender_name':'Frank\x00 Example','question':question or 'Question '+str(number),
                'created':f'2026-10-29T10:00:{number:02d}.000Z','destination':{'kind':'chat','chat_id':conversation}}
        self.store.ingest_event(conversation,[record])
        row=self.store.db.execute('SELECT key FROM messages WHERE source_id=? AND conversation=?',(str(number),conversation)).fetchone()
        self.store.update(row[0],'sent',reply='Answer '+str(number),response_id='reply-'+str(number))
        return row[0]

    def test_six_default_exchanges_survive_restart_and_do_not_cross_senders_or_chats(self):
        for n in range(1,9):self.record(n)
        self.record(9,'other');self.record(10,conversation='chat:b')
        self.store.close();self.store=Store(self.path)
        history=self.store.history('chat:a','same')
        self.assertEqual(len(history),12)
        self.assertEqual(history[0],{'role':'user','content':'Question 3'})
        self.assertEqual(history[-1],{'role':'assistant','content':'Answer 8'})
        self.assertEqual(self.store.history('chat:a'),[])
        self.assertEqual(len(self.store.history('chat:a','same',turns=10)),16)

    def test_monitoring_start_is_immutable_durable_and_separate_from_completed_scan_cursor(self):
        self.store.bind('tenant','owner','2026-10-01T00:00:00.000Z')
        boundary='2026-10-29T00:00:00.000Z'
        self.assertIsNone(self.store.monitoring_start('chat:a'))
        self.assertEqual(self.store.monitoring_start('chat:a',boundary),boundary)
        self.assertEqual(self.store.cursor('chat:a',default=''),'')
        self.store.close();self.store=Store(self.path)
        self.assertEqual(self.store.monitoring_start('chat:a','2026-10-30T00:00:00.000Z'),boundary)
        cursor='2026-10-29T01:00:00.000Z'
        self.store.ingest('chat:a',cursor,[])
        self.assertEqual(self.store.cursor('chat:a'),cursor)
        self.assertEqual(self.store.monitoring_start('chat:a'),boundary)
        self.assertIsNone(self.store.monitoring_start('chat:b'))

    def test_withheld_current_and_unsafe_material_never_enter_memory(self):
        first=self.record(1);self.record(2,question=WITHHELD)
        self.record(3,question='access_token='+'synthetic'*4)
        current=self.record(4)
        self.assertEqual(self.store.history('chat:a','same',exclude_key=current),[
            {'role':'user','content':'Question 1'},{'role':'assistant','content':'Answer 1'}])
        for depth in (0,11,True,'6'):
            with self.assertRaises(StateError):self.store.history('chat:a','same',turns=depth)

    def test_sender_name_upgrade_keeps_existing_delivery_records_and_tombstones(self):
        key=self.record(1)
        self.store.close()
        db=sqlite3.connect(self.path)
        db.execute('ALTER TABLE messages DROP COLUMN sender_name')
        db.execute('ALTER TABLE messages DROP COLUMN reply_route');db.commit();db.close()
        self.store=Store(self.path)
        old=self.store.get(key)
        self.assertEqual(old['state'],'sent');self.assertEqual(old['response_id'],'reply-1')
        self.assertIsNone(old['sender_name'])
        self.assertIsNone(old['reply_route'])
        self.record(2)
        names=[row[0] for row in self.store.db.execute('SELECT sender_name FROM messages ORDER BY created')]
        self.assertEqual(names,[None,'Frank Example'])

    def test_recent_progress_is_sent_only_same_conversation_and_bounded(self):
        for number,conversation,state in ((1,'chat:a','sent'),(2,'chat:a','sent'),(3,'chat:b','sent'),(4,'chat:a','uncertain')):
            key=self.record(number,conversation=conversation)
            self.store.clock=lambda:number
            row=self.store.get(key)
            self.store.progress_prepare(row,'Acknowledgement '+str(number))
            self.store.progress_update(key,state)
        self.assertEqual(self.store.recent_progress('chat:a'),['Acknowledgement 2','Acknowledgement 1'])
        self.assertEqual(self.store.recent_progress('chat:a',limit=1),['Acknowledgement 2'])
        for limit in (0,11,True):
            with self.assertRaises(StateError):self.store.recent_progress('chat:a',limit)

    def test_sent_identity_subset_keeps_old_progress_and_thread_boundaries(self):
        first=self.record(1)
        other=self.record(2,conversation='chat:b')
        self.store.progress_prepare(self.store.get(first),'Acknowledgement')
        self.store.progress_update(first,'sent',response_id='ack-1')
        self.store.progress_prepare(self.store.get(other),'Acknowledgement')
        self.store.progress_update(other,'sent',response_id='other-ack')
        self.assertEqual(self.store.sent_ids('chat:a',candidate_ids=['reply-1','ack-1','reply-2','other-ack','manual']),
                         {'reply-1','ack-1'})
        self.assertEqual(self.store.sent_ids('chat:a',candidate_ids=[]),set())
        self.assertEqual(self.store.sent_ids('chat:a'),{'reply-1','ack-1'})
        one={'kind':'channel','team_id':'team','channel_id':'channel','parent_id':'one'}
        two={**one,'parent_id':'two'}
        for number,destination in ((3,one),(4,two)):
            key=self.record(number,conversation='channel:team:channel')
            self.store.db.execute('UPDATE messages SET destination=? WHERE key=?',(json.dumps(destination,sort_keys=True),key))
            self.store.db.commit()
            self.store.progress_prepare(self.store.get(key),'Acknowledgement')
            self.store.progress_update(key,'sent',response_id='ack-'+str(number))
        self.assertEqual(self.store.sent_ids('channel:team:channel',destination=one,
            candidate_ids=['reply-3','reply-4','ack-3','ack-4']),{'reply-3','ack-3'})

    def test_sent_identity_lookup_rejects_unbounded_or_invalid_candidates(self):
        for candidates in ('reply',iter(['reply']),[None],[''],['x'*513],['id']*(SENT_ID_CANDIDATES+1)):
            with self.subTest(kind=type(candidates).__name__),self.assertRaises(StateError):
                self.store.sent_ids('chat:a',candidate_ids=candidates)
        candidates=['candidate-'+str(n) for n in range(SENT_ID_CANDIDATES)]
        self.assertEqual(self.store.sent_ids('chat:a',candidate_ids=candidates),set())

    def test_retention_is_scheduled_and_preserves_identity_and_unresolved_work(self):
        now=[1900000000.0]
        self.store.clock=lambda:now[0]
        first=self.record(1)
        second=self.record(2)
        self.store.update(second,'uncertain',reply='Must survive',sending_at=now[0]-15*86400)
        self.store.progress_prepare(self.store.get(first),'Old acknowledgement')
        self.store.progress_update(first,'sent',response_id='old-ack')
        old=now[0]-15*86400
        self.store.db.execute('UPDATE messages SET updated=?',(old,))
        self.store.db.execute('UPDATE progress SET updated=?',(old,))
        self.store.db.commit()
        self.store.prune()
        self.assertEqual(self.store.get(first)['question'],'')
        self.assertIsNone(self.store.get(first)['reply'])
        self.assertEqual(self.store.get(second)['reply'],'Must survive')
        self.assertEqual(self.store.get(second)['state'],'uncertain')
        self.assertEqual(self.store.progress_get(first)['reply'],'')
        self.assertEqual(self.store.sent_ids('chat:a',candidate_ids=['reply-1','old-ack']),{'reply-1','old-ack'})
        changes=self.store.db.total_changes
        self.store.prune()
        self.assertEqual(self.store.db.total_changes,changes)
        now[0]+=RETENTION_MAINTENANCE_SECONDS
        self.store.prune()
        self.assertEqual(self.store.db.total_changes,changes)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0],2)
        self.store.close();self.store=Store(self.path)
        self.assertEqual(self.store.get(first)['response_id'],'reply-1')
        self.assertEqual(self.store.get(second)['state'],'uncertain')

    def test_new_store_can_reclaim_pages_without_rewriting_legacy_layout(self):
        self.assertEqual(self.store.db.execute('PRAGMA auto_vacuum').fetchone()[0],2)
        self.store.close()
        legacy=Path(self.temp.name)/'legacy.sqlite'
        with closing(sqlite3.connect(legacy)) as db:
            db.execute('CREATE TABLE marker(value TEXT)')
            db.execute("INSERT INTO marker VALUES ('legacy')")
            db.commit()
        self.store=Store(legacy)
        self.assertEqual(self.store.db.execute('PRAGMA auto_vacuum').fetchone()[0],0)
        self.assertEqual(self.store.db.execute('SELECT value FROM marker').fetchone()[0],'legacy')

    def test_large_archived_history_uses_bounded_candidate_lookup(self):
        destination=json.dumps({'kind':'chat','chat_id':'a'},sort_keys=True)
        self.store.db.executemany('''INSERT INTO messages(key,conversation,source_id,destination,sender,
            question,created,state,response_id,updated) VALUES (?,?,?,?,?,'','2026-01-01T00:00:00Z','sent',?,1)''',
            ((str(n),'chat:a',str(n),destination,'same','response-'+str(n)) for n in range(12000)))
        self.store.db.commit()
        candidates=['response-5','response-11999','manual']
        self.assertEqual(self.store.sent_ids('chat:a',candidate_ids=candidates),{'response-5','response-11999'})
        for table in ('messages','progress'):
            plan=self.store.db.execute('EXPLAIN QUERY PLAN SELECT response_id FROM '+table+
                " WHERE response_id IN ('one','two') AND conversation='chat:a' AND state='sent'").fetchall()
            self.assertTrue(any('SEARCH' in row[3] and 'response_identity' in row[3] for row in plan))

    def test_new_store_reclaims_only_a_bounded_free_page_batch_without_erasing_ids(self):
        self.store.clock=lambda:1900000000.0
        destination=json.dumps({'kind':'chat','chat_id':'a'},sort_keys=True)
        self.store.db.executemany('''INSERT INTO messages(key,conversation,source_id,destination,sender,
            question,reply,created,state,response_id,updated) VALUES (?,?,?,?,?,?,?,'2026-01-01T00:00:00Z','sent',?,1)''',
            ((str(n),'chat:a',str(n),destination,'same','q'*6000,'r'*6000,'response-'+str(n)) for n in range(500)))
        self.store.db.commit()
        before=self.store.db.execute('PRAGMA page_count').fetchone()[0]
        self.store.prune()
        after=self.store.db.execute('PRAGMA page_count').fetchone()[0]
        self.assertGreater(before-after,0)
        # SQLite may remove an additional pointer-map bookkeeping page.
        self.assertLessEqual(before-after,257)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0],500)
        self.assertEqual(self.store.sent_ids('chat:a',candidate_ids=['response-1','response-499']),{'response-1','response-499'})


if __name__=='__main__':unittest.main()
