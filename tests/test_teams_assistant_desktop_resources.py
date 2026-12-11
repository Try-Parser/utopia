"""Offline resource ownership and bounded child diagnostics regressions."""
from contextlib import closing
import gc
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import DesktopController
from teams_assistant.desktop_diagnostics import read_history
from teams_assistant.logs import ChildLogs
from teams_assistant.state import Store


class CompletedChild:
    returncode = 0
    def poll(self):
        return self.returncode


class DesktopResourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'config.json'
        self.path.write_text(json.dumps({'provider':'codex',
            'client_id':'11111111-1111-4111-8111-111111111111',
            'tenant_id':'22222222-2222-4222-8222-222222222222',
            'webhook':{'mode':'automatic','port':8791,'public_url':''}}))
        self.controller = DesktopController(self.path, clock=lambda:1000,
            popen=lambda *_args, **_kwargs:CompletedChild(),
            auth_reader=lambda *_:{'signed_in':True,'interactive_login_required':False},
            channel_reader=lambda *_:{'state':'ready'})
        self.controller.provider_checked = 1000
        self.addCleanup(self.controller.close)

    def database(self):
        path = self.root / 'delivery.sqlite3'
        with closing(Store(path, clock=lambda:1000)):
            pass
        return path

    def test_all_desktop_database_reads_and_learning_write_close_without_gc(self):
        path = self.database()
        real_connect = sqlite3.connect
        connections = []
        def connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connections.append(connection)
            return connection
        with patch('teams_assistant.desktop_diagnostics.sqlite3.connect', side_effect=connect):
            self.assertEqual(read_history(path), [])
            self.assertEqual(self.controller.review_learning(), [])
            self.controller.forget_learning()
        self.assertEqual(len(connections), 3)
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute('SELECT 1')
        with closing(real_connect(path)) as db:
            self.assertEqual(db.execute("SELECT value FROM metadata WHERE key='learning_cutoff'").fetchone()[0], '1000')

    def test_desktop_database_failure_paths_close_without_gc(self):
        path = self.database()
        real_connect = sqlite3.connect
        connections = []
        def connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connections.append(connection)
            return connection
        with closing(real_connect(path)) as db:
            db.execute('DROP TABLE messages')
        with patch('teams_assistant.desktop_diagnostics.sqlite3.connect', side_effect=connect):
            with self.assertRaises(sqlite3.OperationalError):
                read_history(path)
            with self.assertRaises(sqlite3.OperationalError):
                self.controller.review_learning()
            with patch.object(Store, 'forget_learning', side_effect=RuntimeError('fixture failure')):
                with self.assertRaises(RuntimeError):
                    self.controller.forget_learning()
        self.assertEqual(len(connections), 3)
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute('SELECT 1')

    def test_repeated_refresh_and_completed_signins_leave_no_handles_without_gc(self):
        path = self.database()
        gc.collect()
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            descriptors = Path('/proc/self/fd')
            before = len(list(descriptors.iterdir())) if descriptors.exists() else None
            before_threads = len(threading.enumerate())
            for _ in range(250):
                read_history(path)
            for _ in range(100):
                self.controller.reconnect()
                self.controller.snapshot()
            self.assertEqual(self.controller.child_logs, [])
            self.assertEqual(self.controller.log_handles, [])
            self.assertEqual(len(threading.enumerate()), before_threads)
            if before is not None:
                self.assertEqual(len(list(descriptors.iterdir())), before)
        finally:
            if was_enabled:
                gc.enable()

    def test_child_output_is_bounded_while_running_and_reaped_after_completion(self):
        release = self.root / 'release-child'
        script = ("import os,time;from pathlib import Path\n"
            "os.write(1,b'A'*20000+b'LAST-STDOUT')\n"
            "os.write(2,b'B'*20000+b'LAST-STDERR')\n"
            "while not Path(" + repr(str(release)) + ").exists():time.sleep(.01)\n")
        def spawn(_argv, **options):
            return subprocess.Popen([sys.executable, '-c', script], **options)
        self.controller.popen = spawn
        with patch('teams_assistant.logs.LOG_MAX_BYTES', 4096), patch('teams_assistant.logs.READ_BYTES', 1024):
            child = self.controller._spawn('login', 'login-desktop')
            self.addCleanup(lambda:child.poll() is None and child.kill())
            deadline = time.monotonic() + 10
            while not all(marker in (self.root / ('login-desktop' + suffix)).read_bytes()
                    for suffix, marker in (('.log', b'LAST-STDOUT'), ('.err', b'LAST-STDERR'))):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            self.assertIsNone(child.poll())
            self.assertTrue(all(stream.closed for stream in self.controller.child_logs[0][1].writes))
            self.assertTrue(all(path.stat().st_size <= 4096 for path in self.root.glob('login-desktop.*')))
            release.touch()
            child.wait(timeout=10)
            self.controller.snapshot()
        self.assertEqual(self.controller.child_logs, [])
        for suffix, marker in (('.log', b'LAST-STDOUT'), ('.err', b'LAST-STDERR')):
            current = self.root / ('login-desktop' + suffix)
            backup = current.with_name(current.name + '.1')
            self.assertLessEqual(current.stat().st_size, 4096)
            self.assertLessEqual(backup.stat().st_size, 4096)
            self.assertIn(marker, current.read_bytes())
            self.assertFalse(current.with_name(current.name + '.2').exists())

    def test_spawn_failure_and_drainer_failure_release_all_parent_resources(self):
        captured = []
        def failure(_argv, **options):
            captured.extend((options['stdout'], options['stderr']))
            raise OSError('fixture spawn failure')
        self.controller.popen = failure
        with self.assertRaises(OSError):
            self.controller._spawn('login', 'login-desktop')
        self.assertTrue(all(stream.closed for stream in captured))
        self.assertEqual(self.controller.child_logs, [])
        children = []
        def spawn(_argv, **options):
            child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'], **options)
            children.append(child)
            return child
        self.controller.popen = spawn
        start = threading.Thread.start
        started = []
        def partial_start(thread):
            if started:
                raise RuntimeError('fixture thread failure')
            started.append(thread)
            return start(thread)
        with patch('teams_assistant.logs.threading.Thread.start', new=partial_start):
            with self.assertRaises(RuntimeError):
                self.controller._spawn('login', 'login-desktop')
        self.assertIsNotNone(children[0].poll())
        self.assertFalse(started[0].is_alive())
        self.assertEqual(self.controller.child_logs, [])

    def test_unavailable_log_keeps_draining_and_does_not_block_child_exit(self):
        def spawn(_argv, **options):
            return subprocess.Popen([sys.executable, '-c', "import os;os.write(1,b'x'*2000000)"], **options)
        self.controller.popen = spawn
        with patch('teams_assistant.logs._Archive.write', side_effect=OSError('fixture full disk')):
            child = self.controller._spawn('login', 'login-desktop')
            self.addCleanup(lambda:child.poll() is None and child.kill())
            child.wait(timeout=10)
            self.controller.snapshot()
        self.assertEqual(child.returncode, 0)
        self.assertEqual(self.controller.child_logs, [])

    def test_extra_inherited_writer_cannot_keep_a_completed_child_drainer_alive(self):
        logs = ChildLogs(self.root, 'login-desktop')
        inherited = os.dup(logs.writes[0].fileno())
        try:
            logs.start()
            logs.close()
            self.assertTrue(all(not thread.is_alive() for thread in logs.threads))
            self.assertTrue(all(stream.closed for stream in logs.reads))
        finally:
            os.close(inherited)
            logs.close()

    def test_oversized_existing_owned_logs_are_trimmed_and_unknown_paths_rejected(self):
        for suffix in ('.log', '.err', '.log.1', '.err.1'):
            (self.root / ('login-desktop' + suffix)).write_bytes(b'old-' * 3000 + b'RECENT')
        with patch('teams_assistant.logs.LOG_MAX_BYTES', 4096):
            logs = ChildLogs(self.root, 'login-desktop')
            logs.close()
        for path in self.root.glob('login-desktop.*'):
            self.assertEqual(path.stat().st_size, 4096)
            self.assertTrue(path.read_bytes().endswith(b'RECENT'))
        with self.assertRaises(ValueError):
            ChildLogs(self.root, '../outside')

    def test_substituted_log_link_never_modifies_target(self):
        target = self.root / 'unrelated.txt'
        target.write_bytes(b'PRIVATE FIXTURE')
        link = self.root / 'login-desktop.log'
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            return  # Windows may withhold local symlink creation permission.
        with self.assertRaises((OSError, ValueError)):
            ChildLogs(self.root, 'login-desktop')
        self.assertEqual(target.read_bytes(), b'PRIVATE FIXTURE')

    def test_substituted_hardlink_never_truncates_an_unrelated_file(self):
        target = self.root / 'unrelated.txt'
        target.write_bytes(b'PRIVATE FIXTURE')
        (self.root / 'login-desktop.log').hardlink_to(target)
        with self.assertRaises(ValueError):
            ChildLogs(self.root, 'login-desktop')
        self.assertEqual(target.read_bytes(), b'PRIVATE FIXTURE')


if __name__ == '__main__':
    unittest.main()
