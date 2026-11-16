"""Offline churn and process-lifetime regression checks; no real AI executable."""
from datetime import datetime,timezone
from contextlib import contextmanager
import gc
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import graph,owned_process as process_module
from teams_assistant.engine import Assistant,utc
from teams_assistant.graph import ApiError
from teams_assistant.provider import _run,ProviderError,MAX_OUTPUT
from teams_assistant.resource_limits import MEMBER_CACHE_ENTRIES,MEMBER_CACHE_SECONDS,DIAGNOSTIC_ENTRIES,SENT_ID_CANDIDATES
from teams_assistant.state import Store
from test_teams_assistant_engine import FakeGraph,FakeKnowledge,FakeAI,TENANT,message


class Catalog:
    def __init__(self):self.entries=[]
    def refresh(self,enabled=False,force=False):return self.entries if enabled else []


class WorkerResourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=[1000]
        self.store=Store(Path(self.temp.name)/'delivery.sqlite3',clock=lambda:self.now[0]);self.addCleanup(self.store.close)
        self.graph=FakeGraph()
        self.config={'tenant_id':TENANT,'pause_on_manual_reply':True,'reply_behavior':{'discover_channels':True}}
        self.worker=self.make_worker();self.now[0]=1100

    def make_worker(self):
        worker=Assistant(self.config,self.graph,FakeKnowledge(),FakeAI(),self.store,clock=lambda:self.now[0])
        worker.initialize();return worker

    def test_member_cache_churn_is_bounded_and_expired_entries_are_released(self):
        for index in range(MEMBER_CACHE_ENTRIES*4):
            self.worker._trusted_members('chat-'+str(index))
        self.assertEqual(len(self.worker.member_cache),MEMBER_CACHE_ENTRIES)
        self.now[0]+=MEMBER_CACHE_SECONDS+1
        self.worker._trusted_members('current')
        self.assertEqual(list(self.worker.member_cache),['current'])

    def test_hot_member_cache_entry_is_retained_but_fresh_membership_still_wins(self):
        for index in range(MEMBER_CACHE_ENTRIES):self.worker._trusted_members(str(index))
        self.worker._trusted_members('0');self.worker._trusted_members('new')
        self.assertIn('0',self.worker.member_cache);self.assertNotIn('1',self.worker.member_cache)
        self.graph.external=True
        self.assertEqual(self.worker._trusted_members('0',refresh=True),set())
        self.graph.external=False
        self.assertEqual(self.worker._trusted_members('0',refresh=True),{'me','colleague'})

    def test_failed_removed_chats_cannot_grow_diagnostic_map_forever(self):
        self.graph.fail_read=True
        self.worker._scan_chats([{'id':'missing-'+str(index),'chatType':'group'}
                                for index in range(DIAGNOSTIC_ENTRIES*3)])
        self.assertEqual(len(self.worker.errors),DIAGNOSTIC_ENTRIES)
        self.assertIn('chat:missing-'+str(DIAGNOSTIC_ENTRIES*3-1),self.worker.errors)

    def test_channel_churn_drops_memory_entries_but_keeps_first_approved_boundary_after_restart(self):
        catalog=Catalog();self.worker.channel_discovery=catalog
        for index in range(MEMBER_CACHE_ENTRIES*2):
            catalog.entries=[{'team_id':'team','channel_id':str(index),'allowed_users':['me','colleague']}]
            self.worker.approved_channels();self.now[0]+=1
        self.assertEqual(len(self.worker._automatic_channel_starts),1)
        first=self.store.monitoring_start('channel:team:0')
        self.assertEqual(first,utc(datetime.fromtimestamp(1100,timezone.utc)))
        catalog.entries=[];self.worker.approved_channels()
        self.assertEqual(self.worker._automatic_channel_starts,{})
        self.now[0]+=1000
        self.worker=self.make_worker();self.worker.channel_discovery=catalog
        catalog.entries=[{'team_id':'team','channel_id':'0','allowed_users':['me','colleague']}]
        self.worker.approved_channels()
        self.assertEqual(self.worker._automatic_channel_starts[('team','0')],first)
        self.assertEqual(self.store.cursor('channel:team:0',default=''),'')

    def test_manual_reply_guard_uses_only_bounded_fetched_ids_including_progress(self):
        count=SENT_ID_CANDIDATES+2
        destination={'kind':'chat','chat_id':'chat'}
        original=message('original',when=1010)
        self.store.ingest_event('chat:chat',[{'id':original['id'],'sender':'colleague','question':'Question',
            'created':original['createdDateTime'],'destination':destination}])
        row=dict(self.store.db.execute("SELECT * FROM messages WHERE source_id='original'").fetchone())
        with self.store.db:
            self.store.db.executemany('''INSERT INTO messages
                (key,conversation,source_id,destination,sender,question,created,state,reply,response_id,updated)
                VALUES(?,?,?,?,?,?,?,'sent','Known automated reply',?,?)''',[
                ('fixture-'+str(i),'chat:chat','old-source-'+str(i),json.dumps(destination,sort_keys=True),
                 'colleague','Old question',utc(datetime.fromtimestamp(900,timezone.utc)),'own-'+str(i),1000)
                 for i in range(count)])
            self.store.db.execute("INSERT INTO progress(message_key,conversation,reply,state,response_id,updated) VALUES(?,?,?,'sent',?,?)",
                (row['key'],'chat:chat','Checking the project','own-progress',1050))
        self.graph.incoming=[original,*[message('own-'+str(i),sender='me',when=1020) for i in range(count)],
                             message('own-progress',sender='me',when=1021)]
        with patch.object(self.store,'sent_ids',wraps=self.store.sent_ids) as lookup, \
             patch.object(self.graph,'messages',wraps=self.graph.messages) as fetch:
            self.assertTrue(self.worker._can_send(row,destination))
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(lookup.call_count,2)
            self.assertTrue(all(0<len(call.kwargs['candidate_ids'])<=SENT_ID_CANDIDATES for call in lookup.call_args_list))
        self.graph.incoming.append(message('manual-after-chunk',sender='me',when=1022))
        self.assertFalse(self.worker._can_send(row,destination))
        self.assertEqual(self.store.get(row['key'])['state'],'ignored')


class VaultLockResourcesTests(unittest.TestCase):
    def test_unused_vault_lock_keys_release_without_breaking_waiter_serialization(self):
        with tempfile.TemporaryDirectory() as directory:
            for index in range(400):
                with graph._vault_lock(Path(directory)/str(index)):pass
            gc.collect()
            self.assertFalse(any(str(directory) in key for key in graph._THREAD_LOCKS))
            path=Path(directory)/'shared';entered=threading.Event();release=threading.Event();order=[]
            def first():
                with graph._vault_lock(path):order.append('first');entered.set();release.wait(2)
            def second():
                entered.wait(2)
                with graph._vault_lock(path):order.append('second')
            one=threading.Thread(target=first);two=threading.Thread(target=second)
            one.start();two.start();self.assertTrue(entered.wait(2))
            time.sleep(.03);gc.collect();self.assertEqual(order,['first'])
            release.set();one.join(2);two.join(2)
            self.assertEqual(order,['first','second'])
            self.assertFalse(one.is_alive() or two.is_alive())


class ProcessResourcesTests(unittest.TestCase):
    def child_running(self,pid):
        if os.name=='nt':
            import ctypes
            from ctypes import wintypes
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            kernel.OpenProcess.argtypes=(wintypes.DWORD,wintypes.BOOL,wintypes.DWORD)
            kernel.OpenProcess.restype=wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes=(wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD))
            kernel.CloseHandle.argtypes=(wintypes.HANDLE,)
            handle=kernel.OpenProcess(0x1000,False,pid)
            if not handle:return ctypes.get_last_error()==5
            try:
                result=wintypes.DWORD()
                if not kernel.GetExitCodeProcess(handle,ctypes.byref(result)):return True
                return result.value==259
            finally:kernel.CloseHandle(handle)
        if os.name=='posix':
            try:
                if Path('/proc',str(pid),'stat').read_text().split()[2]=='Z':
                    try:os.waitpid(pid,os.WNOHANG)
                    except ChildProcessError:pass
                    return False
            except FileNotFoundError:return False
        try:os.kill(pid,0)
        except ProcessLookupError:return False
        return True

    def check_descendant(self,tail,expected_error=False,timeout=1):
        with tempfile.TemporaryDirectory() as directory:
            pidfile=Path(directory)/'fixture-child.pid'
            script=Path(directory)/'fixture-parent.py'
            script.write_text("import subprocess,sys,time,json\nchild=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
                +"open("+repr(str(pidfile))+",'w').write(str(child.pid))\n"+tail,encoding='utf-8')
            baseline=threading.active_count();started=time.monotonic()
            @contextmanager
            def ready_process(command,**kwargs):
                # Synchronize the actual fixture child before testing timeout
                # cleanup; a slow container startup must not skip that scenario.
                with process_module.owned_process(command,**kwargs) as process:
                    deadline=time.monotonic()+2
                    while not (pidfile.exists() and pidfile.read_text().isdigit()):
                        if time.monotonic()>=deadline:self.fail('Fake child did not initialize')
                        time.sleep(.005)
                    yield process
            try:
                with patch('teams_assistant.provider.owned_process',ready_process):
                    if expected_error:
                        with self.assertRaises(ProviderError):
                            _run([sys.executable,str(script)],input='{}',cwd=directory,env=os.environ.copy(),timeout=timeout,provider='codex')
                    else:
                        self.assertEqual(_run([sys.executable,str(script)],input='{}',cwd=directory,
                            env=os.environ.copy(),timeout=timeout,provider='codex').returncode,0)
                self.assertLess(time.monotonic()-started,3)
                child=int(pidfile.read_text())
                deadline=time.monotonic()+1
                while self.child_running(child) and time.monotonic()<deadline:time.sleep(.01)
                self.assertFalse(self.child_running(child),'The fake provider child outlived its owned context')
                self.assertEqual(threading.active_count(),baseline)
            finally:
                if pidfile.exists():
                    child=int(pidfile.read_text())
                    if self.child_running(child):
                        import signal
                        os.kill(child,signal.SIGTERM if os.name=='nt' else signal.SIGKILL)

    def test_successful_parent_exit_cannot_leave_pipe_readers_or_child(self):
        self.check_descendant("sys.stdin.read()\nprint(json.dumps({'type':'turn.completed'}),flush=True)\n")

    def test_timeout_stops_descendants_and_pipe_readers(self):
        self.check_descendant('time.sleep(30)\n',expected_error=True,timeout=.15)

    def test_forbidden_event_and_oversized_output_stop_descendants(self):
        self.check_descendant("print(json.dumps({'type':'item.started','item':{'type':'command_execution'}}),flush=True)\ntime.sleep(30)\n",expected_error=True)
        self.check_descendant("sys.stdin.read()\nsys.stderr.write('x'*"+str(MAX_OUTPUT+1000)+")\nsys.stderr.flush()\ntime.sleep(30)\n",expected_error=True)

    def test_repeated_short_inferences_leave_no_handles_or_threads(self):
        before=threading.active_count()
        descriptors=len(list(Path('/proc/self/fd').iterdir())) if os.name=='posix' else None
        for _ in range(20):
            _run([sys.executable,'-c',"import sys;sys.stdin.read();print('{\"type\":\"turn.completed\"}')"],
                input='{}',cwd=str(ROOT),env=os.environ.copy(),timeout=2,provider='codex')
        self.assertEqual(threading.active_count(),before)
        if descriptors is not None:self.assertEqual(len(list(Path('/proc/self/fd').iterdir())),descriptors)

    def test_thread_start_faults_close_owned_streams_and_return_redacted_availability(self):
        real_start=threading.Thread.start
        real_popen=subprocess.Popen
        baseline=threading.active_count()
        for failed_start in (1,2,3):
            for already_started in (False,True):
                with self.subTest(failed_start=failed_start,already_started=already_started):
                    children=[];calls=[0]
                    def capture_process(*args,**kwargs):
                        process=real_popen(*args,**kwargs);children.append(process);return process
                    def start(thread):
                        calls[0]+=1
                        if calls[0]==failed_start:
                            if already_started:real_start(thread)
                            raise RuntimeError('private fixture startup diagnostics')
                        return real_start(thread)
                    with patch.object(threading.Thread,'start',start), \
                         patch.object(process_module.subprocess,'Popen',capture_process):
                        with self.assertRaisesRegex(ProviderError,'could not start the local reply threads') as error:
                            _run([sys.executable,'-c','import time;time.sleep(30)'],input='{}',
                                cwd=str(ROOT),env=os.environ.copy(),timeout=1,provider='codex')
                    self.assertNotIn('private fixture',str(error.exception))
                    self.assertEqual(len(children),1)
                    self.assertIsNotNone(children[0].poll())
                    self.assertTrue(all(pipe.closed for pipe in (children[0].stdin,children[0].stdout,children[0].stderr)))
                    self.assertEqual(threading.active_count(),baseline)

    def test_repeated_thread_start_failures_without_retained_children_keep_real_descriptors_stable(self):
        real_start=threading.Thread.start
        state={'calls':0,'failed_start':1,'already_started':False}
        def start(thread):
            state['calls']+=1
            if state['calls']==state['failed_start']:
                if state['already_started']:real_start(thread)
                raise RuntimeError('fixture startup denied')
            return real_start(thread)
        descriptors=len(list(Path('/proc/self/fd').iterdir())) if os.name=='posix' else None
        baseline=threading.active_count();was_enabled=gc.isenabled()
        gc.disable()
        try:
            with patch.object(threading.Thread,'start',start):
                for index in range(100):
                    state.update(calls=0,failed_start=index%3+1,already_started=bool(index%2))
                    with self.assertRaises(ProviderError):
                        _run([sys.executable,'-c','import time;time.sleep(30)'],input='{}',
                            cwd=str(ROOT),env=os.environ.copy(),timeout=1,provider='codex')
            self.assertEqual(threading.active_count(),baseline)
            if descriptors is not None:self.assertEqual(len(list(Path('/proc/self/fd').iterdir())),descriptors)
        finally:
            if was_enabled:gc.enable()

    def test_failed_windows_job_attachment_closes_unexposed_process_pipes(self):
        class FakeProcess:
            def __init__(self):
                self.stdin,self.stdout,self.stderr=(io.BytesIO() for _ in range(3))
            def poll(self):return None
            def kill(self):pass
            def wait(self,timeout):return 0
        class FailedJob:
            def attach_and_resume(self,process):raise OSError('fixture job denied')
            def close(self):pass
        process=FakeProcess()
        with patch.object(process_module.os,'name','nt'), \
             patch.object(process_module.subprocess,'Popen',return_value=process), \
             patch('teams_assistant.relay._WindowsJob',FailedJob):
            with self.assertRaises(process_module.ProcessOwnershipError):
                with process_module.owned_process(['fixture']):self.fail('Unowned process must not be exposed')
        self.assertTrue(all(pipe.closed for pipe in (process.stdin,process.stdout,process.stderr)))


if __name__=='__main__':unittest.main()
