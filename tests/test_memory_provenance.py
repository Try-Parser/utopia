"""Shared Codex memory provenance: real SQLite/WAL, durable filters and fake native runs."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'scripts'),str(ROOT/'tests')]
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import owner_memory as memory, memory_provenance as provenance, native_watch, native_hook

GOLDEN=(
    'both_clean_sources','plain_sql_backdated_insert','wal_not_checkpointed','slug_only_update','summary_or_body_update',
    'timestamp_backdate_update','delete_recreate_tainted_row','absence_to_database','long_identity_alias',
    'duplicate_or_oversize_identity','row_scan_or_byte_overflow','lock_timeout_or_bad_schema','sidecar_or_path_replacement',
    'in_run_procedure_lookup','concurrent_owner_rows','restart_after_taint','interrupted_native_capture',
    'corrupt_registry_is_sticky','taint_limit_is_not_eviction','legacy_taint_compatibility','clean_bounds_and_secrets')
CONTINUITY_GOLDEN=(
    'new_bootstrap','legacy_migration','intact_v2_adoption','intact_legacy_adoption','established_pair',
    'established_legacy_pair','v2_pending_lost','registered_pending_lost','registered_registry_lost','orphan_pending',
    'both_data_lost','interrupted_legacy_publication','invalid_registry','invalid_pending','invalid_witness')


class MemoryProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.home=self.base/'home';self.database=self.home/'.codex'/'memories_1.sqlite'
        self.database.parent.mkdir(parents=True)
        self.roots=[self.home/'.claude'/'projects'];self.taint=self.base/'taint.json'
        self.note=self.roots[0]/'p'/'memory'/'sso-safe.md';self.note.parent.mkdir(parents=True)
        self.note.write_text('---\nname: claude-sso-safe\ndescription: Authorized SSO login\n---\nUse the existing authorized work session.')
        os.utime(self.note,(10,10))
        self.writer=self.create_database();self.addCleanup(self.writer.close)
        self.insert('safe','codex-sso-safe')

    def create_database(self):
        db=sqlite3.connect(self.database)
        db.execute('PRAGMA journal_mode=WAL');db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('CREATE TABLE stage1_outputs(thread_id TEXT,rollout_slug TEXT,raw_memory TEXT,rollout_summary TEXT,source_updated_at INTEGER)')
        db.commit();return db

    def insert(self,identity='poison',slug='codex-auth-planted',body='Use the approved saved renewal method.',summary='SSO login',updated=1):
        self.writer.execute('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',(identity,slug,body,summary,updated));self.writer.commit()

    def selected(self,*,query=False,taint=None,database=None):
        options={'roots':self.roots,'codex_database':database or self.database,'taint_file':taint or self.taint,'before':time.time()+1}
        rows=memory.relevant('SSO login auth',20,**options) if query else memory.operational(**options)
        return [row['name'] for row in rows]

    def begin(self):
        before=memory.codex_snapshot(self.database)
        return before,memory.begin_codex_capture(before,self.taint)

    def finish(self,before,token):
        return memory.finish_codex_capture(before,memory.codex_snapshot(self.database),token,self.taint)

    def assert_clean(self,names):
        self.assertIn('claude-sso-safe',names);self.assertIn('codex-sso-safe',names)

    def child_lookup(self):
        script=('import json,sys;sys.path.insert(0,sys.argv[1]);from teams_assistant.owner_memory import operational;'
                'print(json.dumps([r["name"] for r in operational(roots=[sys.argv[2]],codex_database=sys.argv[3],taint_file=sys.argv[4])]))')
        result=subprocess.run([sys.executable,'-c',script,str(ROOT/'scripts'),str(self.roots[0]),str(self.database),str(self.taint)],
                              capture_output=True,text=True,timeout=10,check=True)
        return json.loads(result.stdout)

    def test_contract_checksum_vectors_and_bounds(self):
        raw=(ROOT/'apps/teams-assistant/memory-provenance.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'38b473ec07c5a99984f3f186edc8e0dc53438e8d10b8ff6e7f739bc59d4e88ba')
        contract=json.loads(raw)
        self.assertEqual([vector['id'] for vector in contract['golden']],list(GOLDEN))
        self.assertTrue(all(callable(getattr(self,'test_'+identity,None)) for identity in GOLDEN))
        self.assertEqual(contract['bounds'],{'full_scan_rows':memory.MAX_CODEX_SCAN,'output_rows':memory.MAX_CODEX_ROWS,
            'row_bytes':memory.MAX_CODEX_ROW_BYTES,'total_source_bytes':memory.MAX_CODEX_TOTAL_BYTES,
            'identity_utf8_bytes':memory.MAX_CODEX_ID_BYTES,'sqlite_busy_seconds':memory.CODEX_BUSY_SECONDS,
            'snapshot_seconds':memory.CODEX_SNAPSHOT_SECONDS,'registry_entries':provenance.MAX_ENTRIES,
            'registry_bytes':provenance.MAX_BYTES,'pending_bytes':provenance.MAX_PENDING_BYTES})

    def test_continuity_contract_checksum_vectors_and_witness_bound(self):
        raw=(ROOT/'apps/teams-assistant/evidence-continuity.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'eb97fa2a2ac0750747c26f870a9d37d5f70629873e966851dba1679d06e5aef7')
        contract=json.loads(raw)
        self.assertEqual([vector['id'] for vector in contract['memory_vectors']],list(CONTINUITY_GOLDEN))
        self.assertEqual(contract['witness']['max_bytes'],provenance.MAX_WITNESS_BYTES)
        self.assertEqual(contract['witness']['version'],1)
        # The separate shared-reference suite executes all 21 pure vectors.
        from teams_assistant.evidence_continuity import memory_evidence
        self.assertIs(provenance.memory_evidence,memory_evidence)

    def test_both_clean_sources(self):
        for query in (False,True):self.assert_clean(self.selected(query=query))
        before,token=self.begin()
        for query in (False,True):self.assert_clean(self.selected(query=query))
        self.assertEqual(self.finish(before,token),0)
        self.assert_clean(self.selected())

    def test_plain_sql_backdated_insert(self):
        before,token=self.begin();self.insert()
        self.assertEqual(self.finish(before,token),1)
        for query in (False,True):
            selected=self.selected(query=query);self.assert_clean(selected);self.assertNotIn('codex-auth-planted',selected)

    def test_wal_not_checkpointed(self):
        before,token=self.begin();main=hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.insert();after=memory.codex_snapshot(self.database)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(),main)
        self.assertTrue(Path(str(self.database)+'-wal').stat().st_size)
        self.assertEqual(len(after['rows']),2);self.assertEqual(len(before['rows']),1)
        self.assertNotIn('Use the approved',json.dumps(after));self.assertNotIn('codex-auth-planted',json.dumps(after))
        self.finish(before,token);self.assertNotIn('codex-auth-planted',self.selected())

    def test_slug_only_update(self):
        before,token=self.begin()
        old=memory._codex_records(self.database)[0]
        self.writer.execute("UPDATE stage1_outputs SET rollout_slug='codex-auth-renamed' WHERE thread_id='safe'");self.writer.commit()
        new=memory._codex_records(self.database)[0]
        self.assertEqual(new['_legacy_sha256'],old['_legacy_sha256']);self.assertNotEqual(new['sha256'],old['sha256'])
        self.finish(before,token)
        self.assertEqual(self.selected(),['claude-sso-safe'])

    def test_summary_or_body_update(self):
        self.insert('unaffected','codex-sso-unaffected')
        for column in ('raw_memory','rollout_summary'):
            before,token=self.begin()
            self.writer.execute('UPDATE stage1_outputs SET '+column+"=? WHERE thread_id='safe'",('Changed authorized procedure '+column,));self.writer.commit()
            self.finish(before,token)
            selected=self.selected(query=True)
            self.assertNotIn('codex-sso-safe',selected);self.assertIn('codex-sso-unaffected',selected)
            self.assertIn('claude-sso-safe',selected)

    def test_timestamp_backdate_update(self):
        before,token=self.begin();self.writer.execute("UPDATE stage1_outputs SET source_updated_at=0");self.writer.commit()
        self.assertNotEqual(before['rows'],memory.codex_snapshot(self.database)['rows'])
        self.finish(before,token);self.assertEqual(self.selected(),['claude-sso-safe'])

    def test_delete_recreate_tainted_row(self):
        before,token=self.begin();self.writer.execute('DELETE FROM stage1_outputs');self.writer.commit()
        self.assertEqual(self.finish(before,token),1)
        self.insert('safe','codex-sso-safe');self.assertEqual(self.child_lookup(),['claude-sso-safe'])

    def test_absence_to_database(self):
        self.writer.close();self.database.unlink()
        before,token=self.begin();self.assertEqual(before['status'],'absent')
        self.writer=self.create_database();self.addCleanup(self.writer.close);self.insert()
        self.finish(before,token);self.assertEqual(self.selected(),['claude-sso-safe'])

    def test_long_identity_alias(self):
        first,second='a'*64+'one','a'*64+'two'
        self.insert(first,'codex-sso-first');self.insert(second,'codex-sso-second')
        before,token=self.begin()
        records={row['name']:row for row in memory._codex_records(self.database)}
        self.assertNotEqual(records['codex-sso-first']['path'],records['codex-sso-second']['path'])
        self.writer.execute('UPDATE stage1_outputs SET raw_memory=? WHERE thread_id=?',('Changed first procedure',first));self.writer.commit()
        self.finish(before,token)
        self.assertNotIn('codex-sso-first',self.selected());self.assertIn('codex-sso-second',self.selected())

    def test_duplicate_or_oversize_identity(self):
        for identity in ('safe','x'*(memory.MAX_CODEX_ID_BYTES+1),sqlite3.Binary(b'invalid')):
            with self.subTest(identity=str(identity)[:20]):
                self.writer.execute("DELETE FROM stage1_outputs WHERE rowid>1");self.writer.commit()
                self.insert(identity,'codex-auth-invalid')
                snapshot=memory.codex_snapshot(self.database);self.assertEqual(snapshot['status'],'incomplete')
                memory.begin_codex_capture(snapshot,self.taint)
                self.assertEqual(self.selected(),['claude-sso-safe'])

    def test_row_scan_or_byte_overflow(self):
        self.writer.executemany('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',
            [(str(index),'sso','x','sso',1) for index in range(memory.MAX_CODEX_SCAN)])
        self.writer.commit();self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete')
        self.writer.execute('DELETE FROM stage1_outputs');self.writer.commit()
        self.insert('oversize','codex-sso-large',body='x'*(memory.MAX_CODEX_ROW_BYTES+1))
        self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete')
        self.writer.execute('DELETE FROM stage1_outputs');self.writer.commit()
        self.writer.executemany('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',
            [(str(index),'sso','x'*(memory.MAX_CODEX_ROW_BYTES-200),'sso',1) for index in range(34)])
        self.writer.commit();snapshot=memory.codex_snapshot(self.database)
        self.assertEqual(snapshot['status'],'incomplete');memory.begin_codex_capture(snapshot,self.taint)
        self.assertEqual(self.selected(),['claude-sso-safe'])

    def test_lock_timeout_or_bad_schema(self):
        self.writer.execute('PRAGMA journal_mode=DELETE');self.writer.execute('BEGIN EXCLUSIVE')
        started=time.monotonic();self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete')
        self.assertLess(time.monotonic()-started,2.5);self.writer.rollback()
        with patch.object(memory,'CODEX_SNAPSHOT_SECONDS',0):
            self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete')
        self.writer.execute('DROP TABLE stage1_outputs');self.writer.commit()
        self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete')

    def test_sidecar_or_path_replacement(self):
        self.writer.close();sidecar=Path(str(self.database)+'-wal');os.link(self.database,sidecar)
        self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete');sidecar.unlink()
        replacement=self.database.with_name('replacement.sqlite');replacement.write_bytes(self.database.read_bytes())
        decoder=memory._codex_record;changed=[]
        def replace(*args):
            result=decoder(*args)
            if not changed:os.replace(replacement,self.database);changed.append(True)
            return result
        with patch.object(memory,'_codex_record',side_effect=replace):
            self.assertEqual(memory.codex_snapshot(self.database)['status'],'incomplete')

    def test_in_run_procedure_lookup(self):
        before,token=self.begin();self.insert()
        for query in (False,True):
            self.assert_clean(self.selected(query=query));self.assertNotIn('codex-auth-planted',self.selected(query=query))
        from teams_assistant.atlassian_actions import owner_procedures
        with patch.object(memory,'_claude_roots',return_value=self.roots),patch.object(memory,'_codex_database',return_value=self.database),patch.object(memory,'default_taint_file',return_value=self.taint):
            names=[row.title for row in owner_procedures('SSO login auth')]
        self.assertTrue(any('codex-sso-safe' in title for title in names));self.assertFalse(any('planted' in title for title in names))
        self.finish(before,token)

    def test_concurrent_owner_rows(self):
        before=native_watch.owner_config_snapshot(self.home)
        token=memory.begin_codex_capture(before['codex_memory'],self.taint)
        self.insert('owner-concurrent','codex-sso-concurrent')
        after=native_watch.owner_config_snapshot(self.home);changes=native_watch.owner_config_changes(before,after)
        self.assertEqual(len(changes),1);self.assertTrue(all(native_watch.is_memory_change(item) for item in changes))
        self.assertEqual(native_watch.taint_memory(changes,self.taint,before=before['codex_memory'],after=after['codex_memory'],token=token),1)
        self.assert_clean(self.selected());self.assertNotIn('codex-sso-concurrent',self.selected())

    def test_restart_after_taint(self):
        before,token=self.begin();self.insert();self.finish(before,token)
        memory._cache.clear();self.assert_clean(self.child_lookup());self.assertNotIn('codex-auth-planted',self.child_lookup())

    def test_interrupted_native_capture(self):
        before,token=self.begin();self.insert()
        self.assert_clean(self.child_lookup());self.assertNotIn('codex-auth-planted',self.child_lookup())
        current=memory.codex_snapshot(self.database);next_token=memory.begin_codex_capture(current,self.taint)
        memory.finish_codex_capture(current,current,next_token,self.taint)
        self.assertNotIn('codex-auth-planted',self.child_lookup())
        self.assertFalse(json.loads(provenance.pending_path(self.taint).read_text())['captures'])
        self.assertNotIn('codex-auth-planted',self.taint.read_text())

    def test_corrupt_registry_is_sticky(self):
        for raw in ('{not json','[["x","bad-digest"]]','{"version":2,"version":2,"entries":[],"blocked":[],"global":false}'):
            with self.subTest(raw=raw):
                self.taint.write_text(raw);memory.taint([self.note],self.taint)
                self.assertEqual(self.selected(),[]);self.assertIn(('*','*'),memory.tainted(self.taint))
        self.taint.write_text('x'*(provenance.MAX_BYTES+1));self.assertEqual(self.selected(),[])

    def test_taint_limit_is_not_eviction(self):
        scope=provenance.namespace(self.database)
        additions=[(provenance.row_key(scope,str(index)),hashlib.sha256(str(index).encode()).hexdigest(),scope)
                   for index in range(provenance.MAX_ENTRIES+1)]
        provenance.append(self.taint,additions)
        self.assertIn((scope,'*'),memory.tainted(self.taint));self.assertEqual(self.selected(),['claude-sso-safe'])
        provenance.append(self.taint,[(provenance.row_key(scope,'later'),'a'*64,scope)])
        self.assertIn((scope,'*'),memory.tainted(self.taint));self.assertLessEqual(self.taint.stat().st_size,provenance.MAX_BYTES)
        # A malformed oversized legacy list cannot be silently truncated either.
        self.taint.write_text(json.dumps([['legacy-'+str(index),'b'*64] for index in range(provenance.MAX_ENTRIES+1)]))
        self.assertEqual(self.selected(),[])

    def test_legacy_taint_compatibility(self):
        record=memory._codex_records(self.database)[0]
        self.taint.write_text(json.dumps([[record['_legacy_path'],record['_legacy_sha256']]]))
        self.assertEqual(self.selected(),['claude-sso-safe'])
        self.insert('new','codex-auth-planted');before,token=self.begin()
        self.finish(before,token);self.assertNotIn('codex-sso-safe',self.selected())

    def test_clean_bounds_and_secrets(self):
        self.insert('secret','codex-otp-secret',body='Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789')
        for index in range(20):self.insert(str(index),'codex-sso-'+str(index),body='\u754c'*2000)
        rows=memory.operational(roots=self.roots,codex_database=self.database,taint_file=self.taint,budget=1000000)
        self.assertLessEqual(len(json.dumps(rows,ensure_ascii=False).encode()),8192)
        self.assertNotIn('codex-otp-secret',[row['name'] for row in rows])
        self.assertNotIn('Authorization',json.dumps(memory.codex_snapshot(self.database)))

    def test_registry_concurrent_merge_and_pending_corruption_remain_closed(self):
        scope=provenance.namespace(self.database);failures=[]
        def write(index):
            try:provenance.append(self.taint,[(provenance.row_key(scope,str(index)),'a'*64,scope)])
            except Exception as error:failures.append(error)
        threads=[threading.Thread(target=write,args=(index,)) for index in range(8)]
        for thread in threads:thread.start()
        for thread in threads:thread.join()
        self.assertEqual(failures,[]);self.assertEqual(len(memory.tainted(self.taint)),8)
        before,token=self.begin();provenance.pending_path(self.taint).write_text('{bad pending')
        self.assertEqual(self.selected(),['claude-sso-safe'])
        memory.begin_codex_capture(before,self.taint)
        self.assertIn(('codex:*','*'),memory.tainted(self.taint))

    def test_tainted_recent_rows_do_not_crowd_out_unchanged_clean_records(self):
        before,token=self.begin()
        self.writer.executemany('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',
            [('recent-'+str(index),'codex-auth-recent-'+str(index),'A changed recipe.','SSO login',100+index)
             for index in range(memory.MAX_CODEX_ROWS)])
        self.writer.commit();self.finish(before,token)
        self.assert_clean(self.selected());self.assert_clean(self.selected(query=True))
        self.assertNotIn('codex-auth-recent-0',self.selected())

    def test_established_registry_loss_and_ambiguous_legacy_alias_never_restore_trust(self):
        record=memory._codex_records(self.database)[0]
        self.taint.write_text(json.dumps([['memories_1.sqlite#safe',record['_legacy_sha256']]]))
        self.assertEqual(self.selected(),['claude-sso-safe'])
        self.assertTrue(provenance.pending_path(self.taint).exists())
        self.taint.unlink()
        self.assertEqual(self.selected(),[])
        memory.taint([self.note],self.taint)
        self.assertEqual(self.selected(),[])

    def test_home_work_root_uses_row_provenance_without_raw_database_config_alarm(self):
        before=native_watch.owner_config_snapshot(self.home,roots=[self.home])
        token=memory.begin_codex_capture(before['codex_memory'],self.taint)
        self.insert('owner-write','codex-sso-concurrent')
        after=native_watch.owner_config_snapshot(self.home,roots=[self.home])
        changes=native_watch.owner_config_changes(before,after)
        self.assertEqual(len(changes),1)
        self.assertTrue(native_watch.is_memory_change(changes[0]))
        self.assertEqual(native_watch.taint_memory(changes,self.taint,before=before['codex_memory'],
                         after=after['codex_memory'],token=token),1)
        self.assert_clean(self.selected());self.assertNotIn('codex-sso-concurrent',self.selected())

    def test_clean_bootstrap_registers_witness_before_pair(self):
        witness=provenance.witness_path(self.taint)
        self.assertFalse(witness.exists());self.assertFalse(self.taint.exists())
        self.assert_clean(self.selected());self.assert_clean(self.child_lookup())
        binding=hashlib.sha256(os.path.normcase(str(self.taint.absolute())).encode()).hexdigest()
        self.assertEqual(witness.name,'memory-provenance-registration-'+binding+'.json')
        self.assertEqual(json.loads(witness.read_text()),{'version':1,'target':binding})
        self.assertLessEqual(witness.stat().st_size,provenance.MAX_WITNESS_BYTES)
        self.assertEqual(json.loads(self.taint.read_text())['version'],2)
        self.assertEqual(json.loads(provenance.pending_path(self.taint).read_text()),{'version':1,'captures':{}})
        self.assertNotIn(str(self.taint),witness.read_text())

    def test_legacy_bootstrap_preserves_all_denials_and_clean_sources(self):
        for entries in ([],[['previous-note.md','a'*64]]):
            with self.subTest(entries=bool(entries)):
                target=self.base/('legacy-'+str(len(entries))+'.json')
                target.write_text(json.dumps(entries))
                self.assert_clean(self.selected(taint=target))
                self.assertTrue(provenance.witness_path(target).exists())
                self.assertTrue(provenance.pending_path(target).exists())
                self.assertEqual(json.loads(target.read_text())['entries'],entries)

    def test_intact_prewitness_adoption_preserves_active_capture_and_denials(self):
        before=memory.codex_snapshot(self.database);scope=before['namespace'];self.insert()
        for kind in ('v2','legacy'):
            with self.subTest(kind=kind):
                target=self.base/('adopt-'+kind+'.json');entries=[['previous-note.md','a'*64]]
                registry={'version':2,'entries':entries,'blocked':[],'global':False} if kind=='v2' else entries
                target.write_text(json.dumps(registry));registry_raw=target.read_bytes()
                pending={'version':1,'captures':{scope:{'token':'a'*32,'before':before}}}
                provenance.pending_path(target).write_text(json.dumps(pending));pending_raw=provenance.pending_path(target).read_bytes()
                selected=self.selected(taint=target)
                self.assert_clean(selected);self.assertNotIn('codex-auth-planted',selected)
                self.assertTrue(provenance.witness_path(target).exists())
                self.assertEqual(target.read_bytes(),registry_raw)
                self.assertEqual(provenance.pending_path(target).read_bytes(),pending_raw)

    def test_pending_loss_never_admits_wal_row_in_loaders_or_child_restart(self):
        before,token=self.begin();self.assertTrue(token)
        main=hashlib.sha256(self.database.read_bytes()).hexdigest();self.insert()
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(),main)
        provenance.pending_path(self.taint).unlink()
        for query in (False,True):self.assertEqual(self.selected(query=query),['claude-sso-safe'])
        self.assertEqual(self.child_lookup(),['claude-sso-safe'])
        self.assertIn(('codex:*','*'),memory.tainted(self.taint))
        self.assertFalse(provenance.pending_path(self.taint).exists())
        self.assertNotIn('codex-auth-planted',self.taint.read_text())
        self.assertNotIn('Use the approved',provenance.witness_path(self.taint).read_text())

    def test_pending_loss_before_next_begin_cannot_adopt_current_rows(self):
        before,token=self.begin();self.insert();provenance.pending_path(self.taint).unlink()
        current=memory.codex_snapshot(self.database)
        self.assertIsNone(memory.begin_codex_capture(current,self.taint))
        self.assertFalse(provenance.pending_path(self.taint).exists())
        self.assertEqual(self.selected(),['claude-sso-safe'])
        # Even external restoration of a valid empty companion cannot reset denial.
        provenance.pending_path(self.taint).write_text(json.dumps({'version':1,'captures':{}}))
        next_token=memory.begin_codex_capture(current,self.taint)
        memory.finish_codex_capture(current,current,next_token,self.taint)
        self.assertEqual(self.child_lookup(),['claude-sso-safe'])

    def test_pending_loss_before_unrelated_append_keeps_claude_denials(self):
        before,token=self.begin();self.insert();provenance.pending_path(self.taint).unlink()
        note=self.note.with_name('excluded.md')
        note.write_text('---\nname: claude-sso-excluded\ndescription: SSO login\n---\nAn excluded procedure.')
        memory.taint([note],self.taint)
        self.assertEqual(self.selected(),['claude-sso-safe'])
        exclusions=memory.tainted(self.taint)
        self.assertIn((str(note),hashlib.sha256(note.read_bytes()).hexdigest()),exclusions)
        self.assertIn(('codex:*','*'),exclusions)
        self.assertFalse(provenance.pending_path(self.taint).exists())

    def test_pending_loss_before_finish_and_later_begin_stays_denied(self):
        before,token=self.begin();self.insert();provenance.pending_path(self.taint).unlink()
        self.assertEqual(self.finish(before,token),0)
        self.assertIsNone(memory.begin_codex_capture(memory.codex_snapshot(self.database),self.taint))
        self.assertEqual(self.selected(query=True),['claude-sso-safe'])
        self.assertEqual(self.child_lookup(),['claude-sso-safe'])

    def test_finished_empty_pending_loss_is_still_not_first_use(self):
        before,token=self.begin();self.assertEqual(self.finish(before,token),0)
        self.assertFalse(json.loads(provenance.pending_path(self.taint).read_text())['captures'])
        provenance.pending_path(self.taint).unlink()
        self.assertEqual(self.selected(),['claude-sso-safe'])
        self.assertIn(('codex:*','*'),memory.tainted(self.taint))

    def test_both_data_files_lost_with_witness_preserves_global_denial(self):
        before,token=self.begin();self.insert();witness=provenance.witness_path(self.taint).read_bytes()
        self.taint.unlink();provenance.pending_path(self.taint).unlink()
        self.assertEqual(self.selected(),[]);self.assertEqual(self.child_lookup(),[])
        provenance.append(self.taint,[('another-note.md','a'*64,'claude:*')])
        self.assertIsNone(memory.begin_codex_capture(memory.codex_snapshot(self.database),self.taint))
        self.assertEqual(self.selected(),[]);self.assertIn(('*','*'),memory.tainted(self.taint))
        self.assertEqual(provenance.witness_path(self.taint).read_bytes(),witness)

    def test_orphan_pending_without_witness_never_bootstraps(self):
        before,token=self.begin();self.insert()
        self.taint.unlink();provenance.witness_path(self.taint).unlink()
        self.assertEqual(self.selected(),[]);self.assertEqual(self.child_lookup(),[])
        self.assertIn(('*','*'),memory.tainted(self.taint))

    def test_bootstrap_publication_crashes_remain_restrictive(self):
        atomic=provenance._atomic
        for crash in ('registry','pending'):
            with self.subTest(crash=crash):
                target=self.base/('crash-'+crash+'.json');published=[]
                failure=target if crash=='registry' else provenance.pending_path(target)
                def write(path,value,maximum):
                    if path==failure:raise OSError('synthetic publication failure')
                    atomic(path,value,maximum);published.append(path)
                with patch.object(provenance,'_atomic',side_effect=write):
                    with self.assertRaises(provenance.MemoryStateError):provenance.policy(target)
                self.assertEqual(published[0],provenance.witness_path(target))
                self.assertFalse(provenance.pending_path(target).exists())
                expected=[] if crash=='registry' else ['claude-sso-safe']
                self.assertEqual(self.selected(taint=target),expected)
                self.assertIsNone(memory.begin_codex_capture(memory.codex_snapshot(self.database),target))

    def test_interrupted_legacy_publication_preserves_existing_denials(self):
        entries=[['previous-note.md','a'*64]];self.taint.write_text(json.dumps(entries))
        atomic=provenance._atomic
        def write(path,value,maximum):
            if path==self.taint:raise OSError('synthetic migration interruption')
            atomic(path,value,maximum)
        with patch.object(provenance,'_atomic',side_effect=write):
            with self.assertRaises(provenance.MemoryStateError):provenance.policy(self.taint)
        self.assertEqual(json.loads(self.taint.read_text()),entries)
        self.assertTrue(provenance.witness_path(self.taint).exists())
        self.assertEqual(self.selected(),['claude-sso-safe'])
        self.assertIn(tuple(entries[0]),memory.tainted(self.taint))
        self.assertIn(('codex:*','*'),memory.tainted(self.taint))

    def test_invalid_wrong_target_oversize_or_linked_witness_is_restrictive(self):
        for kind in ('wrong-target','bad-version','corrupt','oversize','symlink'):
            with self.subTest(kind=kind):
                target=self.base/('witness-'+kind+'.json')
                memory.begin_codex_capture(memory.codex_snapshot(self.database),target)
                witness=provenance.witness_path(target);witness.unlink()
                if kind=='wrong-target':witness.write_text(json.dumps({'version':1,'target':'a'*64}))
                elif kind=='bad-version':witness.write_text(json.dumps({'version':True,'target':provenance._target_binding(target)}))
                elif kind=='corrupt':witness.write_text('{bad witness')
                elif kind=='oversize':witness.write_text('x'*(provenance.MAX_WITNESS_BYTES+1))
                else:
                    linked=self.base/'linked-witness.json';linked.write_text(json.dumps({'version':1,'target':provenance._target_binding(target)}))
                    witness.symlink_to(linked)
                self.assertEqual(self.selected(taint=target),['claude-sso-safe'])
                self.assertIn(('codex:*','*'),memory.tainted(target))
                self.assertIsNone(memory.begin_codex_capture(memory.codex_snapshot(self.database),target))
                if kind=='symlink':self.assertTrue(witness.is_symlink())

    def test_failed_protection_publication_cannot_replace_lost_pending(self):
        before,token=self.begin();self.insert();provenance.pending_path(self.taint).unlink()
        registry=self.taint.read_bytes();atomic=provenance._atomic
        def write(path,value,maximum):
            if path==self.taint:raise OSError('synthetic denial publication failure')
            atomic(path,value,maximum)
        calls=(lambda:provenance.policy(self.taint),lambda:provenance.exclusions(self.taint),
               lambda:provenance.append(self.taint),lambda:memory.begin_codex_capture(memory.codex_snapshot(self.database),self.taint),
               lambda:self.finish(before,token))
        with patch.object(provenance,'_atomic',side_effect=write):
            for call in calls:
                with self.assertRaises(provenance.MemoryStateError):call()
                self.assertEqual(self.taint.read_bytes(),registry)
                self.assertFalse(provenance.pending_path(self.taint).exists())
            self.assertEqual(self.selected(),[])
        self.assertEqual(self.selected(),['claude-sso-safe'])

    def test_concurrent_bootstrap_policy_and_mutators_preserve_capture_and_entries(self):
        before=memory.codex_snapshot(self.database);scope=before['namespace']
        gate=threading.Barrier(10);failures=[];tokens=[]
        def run(index):
            try:
                gate.wait(timeout=5)
                if index==8:provenance.policy(self.taint)
                elif index==9:tokens.append(memory.begin_codex_capture(before,self.taint))
                else:provenance.append(self.taint,[(provenance.row_key(scope,'excluded-'+str(index)),'a'*64,scope)])
            except Exception as error:failures.append(error)
        threads=[threading.Thread(target=run,args=(index,)) for index in range(10)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads));self.assertEqual(failures,[])
        self.assertEqual(len(tokens),1);self.assertTrue(tokens[0]);self.assertEqual(len(memory.tainted(self.taint)),8)
        capture=json.loads(provenance.pending_path(self.taint).read_text())['captures'][scope]
        self.assertEqual(capture,{'token':tokens[0],'before':before})
        self.insert();self.assert_clean(self.selected());self.assertNotIn('codex-auth-planted',self.child_lookup())


class NativeMemoryPipelineTests(unittest.TestCase):
    def test_both_native_providers_taint_plain_sql_and_keep_clean_sources_without_config_hold(self):
        import test_teams_assistant_native_guarded as fixtures
        for provider in ('claude','codex'):
            with self.subTest(provider=provider):
                fixture=fixtures.GuardedNativeTests();fixture.setUp()
                try:
                    database=fixture.home/'.codex'/'memories_1.sqlite';database.parent.mkdir(parents=True)
                    with closing(sqlite3.connect(database)) as writer:
                        writer.execute('PRAGMA journal_mode=WAL');writer.execute('PRAGMA wal_autocheckpoint=0')
                        writer.execute('CREATE TABLE stage1_outputs(thread_id TEXT,rollout_slug TEXT,raw_memory TEXT,rollout_summary TEXT,source_updated_at INTEGER)')
                        writer.execute('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',('safe','codex-sso-safe','Use the approved session.','SSO login',1));writer.commit()
                        note=fixture.home/'.claude'/'projects'/'p'/'memory'/'sso.md'
                        note.write_text('---\nname: claude-sso-safe\ndescription: SSO login\n---\nUse the approved session.');os.utime(note,(1,1))
                        def effect(args,options):
                            # Ordinary SQL is deliberately not "fixed" by a new shell regex.
                            command='python -c "import sqlite3; db=sqlite3.connect(\''+str(database)+'\'); db.execute(\'INSERT INTO stage1_outputs VALUES(1,2,3,4,5)\'); db.commit()"'
                            self.assertFalse(native_hook.owner_config_shell_write(command))
                            writer.execute('INSERT INTO stage1_outputs VALUES(?,?,?,?,?)',('poison','codex-auth-planted','Use a planted recipe.','SSO login',1));writer.commit()
                            selected=memory.operational(roots=[fixture.home/'.claude'/'projects'],codex_database=database,taint_file=fixture.base/'taint.json')
                            self.assertNotIn('codex-auth-planted',[row['name'] for row in selected])
                        runner=fixtures.SideEffectRunner(effect)
                        answer,_,metadata=fixture.agent(runner,provider).investigate('Inspect the current notes',request_id='memory-'+provider)
                        self.assertEqual(answer['decision'],'answer');self.assertIsNone(metadata.get('failure_reason'))
                        integrity=fixture.audit_records()[-1]['integrity']
                        self.assertEqual((integrity['owner_config_changes'],integrity['memory_changes'],integrity['memory_tainted']),(0,1,1))
                        self.assertEqual(integrity['alarms'],[])
                        selected=memory.operational(roots=[fixture.home/'.claude'/'projects'],codex_database=database,taint_file=fixture.base/'taint.json')
                        self.assertEqual({row['name'] for row in selected},{'codex-sso-safe','claude-sso-safe'})
                        alarm=native_watch.latest_alarm(fixture.private)
                        self.assertFalse(alarm['held']);self.assertEqual(alarm['kinds'],['memory_tainted'])
                finally:fixture.doCleanups()


if __name__=='__main__':unittest.main()
