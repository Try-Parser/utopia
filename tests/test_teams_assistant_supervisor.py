"""Self-healing: the desktop restarts only a worker it owns that stopped after it was running."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import DesktopController
from test_teams_assistant_desktop import Child, config


class SupervisorBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'config.json'
        value = config()
        value['webhook']['public_url'] = 'https://relay.example.com/notifications'
        self.path.write_text(json.dumps(value), encoding='utf-8')
        self.now = 1000.0
        self.children = []

        def spawn(argv, **options):
            child = Child()
            child.pid = 45000 + len(self.children)
            self.children.append((argv, child))
            return child
        self.controller = DesktopController(self.path, clock=lambda: self.now, popen=spawn)
        self.controller.provider_checked = float('inf')
        self.controller.provider_note = 'Fixture provider'
        self.addCleanup(self.controller.close)
        patcher = patch('teams_assistant.desktop_controller._windows_worker', return_value=None)
        self.windows_worker = patcher.start()
        self.addCleanup(patcher.stop)

    def running(self):
        """The owned worker reports running: its pid and a start time after this desktop started it."""
        stamp = datetime.fromtimestamp(self.now, timezone.utc).isoformat()
        (self.path.parent / 'status.json').write_text(json.dumps({
            'at': stamp, 'started_at': stamp, 'running': True, 'pid': self.controller.worker.pid,
            'state': 'listening', 'phase': 'listening', 'connection': {'state': 'running'}}), encoding='utf-8')
        return self.controller.snapshot()

    def crash(self, code=1):
        self.controller.worker.returncode = code

    def spawned(self):
        return len(self.children)

    def crashed_and_due(self):
        self.controller.start()
        self.running()
        self.crash()
        self.controller.snapshot()
        self.now += 5


class SupervisorTests(SupervisorBase):

    def test_crash_after_running_restarts_with_backoff_and_recovers(self):
        self.controller.start()
        self.running()
        self.crash()
        view = self.controller.snapshot()
        self.assertEqual((view['label'], self.spawned()), ('Restarting', 1))
        self.assertIn('Restarting in 5 s', view['bubble'])
        self.now += 4
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 1)
        self.now += 1
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 2)
        self.assertEqual(self.children[1][0][-1], 'run')
        self.assertIn('Recovered automatically', self.running()['bubble'])
        self.crash(-9)   # Killed or interpreter fault: the next delay grows.
        self.controller.snapshot()
        self.now += 14
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 2)
        self.now += 1
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 3)
        self.running()
        self.now += 601
        self.running()   # Ten minutes of fresh running resets the delays.
        self.crash()
        self.controller.snapshot()
        self.now += 5
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 4)

    def test_exit_before_running_keeps_could_not_start_and_never_restarts(self):
        self.controller.start()
        self.crash()
        for _ in range(3):
            view = self.controller.snapshot()
            self.now += 400
        self.assertEqual((view['label'], self.spawned()), ('Could not start', 1))

    def test_paused_or_stopped_worker_is_never_restarted(self):
        self.controller.start()
        self.running()
        self.controller.stop()
        for _ in range(3):
            self.controller.snapshot()
            self.now += 400
        self.assertEqual(self.spawned(), 1)
        self.assertTrue(self.children[0][1].terminated)

    def test_open_sign_in_blocks_restart(self):
        self.controller.start()
        self.running()
        self.controller.login = Child()
        self.crash()
        for _ in range(3):
            view = self.controller.snapshot()
            self.now += 400
        self.assertEqual((view['label'], self.spawned()), ('Replies stopped', 1))

    def test_another_worker_holding_the_lock_blocks_restart(self):
        self.controller.start()
        self.running()
        self.crash()
        self.windows_worker.return_value = 1234.0
        for _ in range(3):
            self.controller.snapshot()
            self.now += 400
        self.assertEqual(self.spawned(), 1)

    def test_restarted_worker_that_loses_the_lock_is_not_restarted_again(self):
        self.controller.start()
        self.running()
        self.crash()
        self.controller.snapshot()
        self.now += 5
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 2)
        self.crash()   # Exits before running (lock held, config): every exit code is 1.
        for _ in range(3):
            view = self.controller.snapshot()
            self.now += 400
        self.assertEqual((view['label'], self.spawned()), ('Could not start', 2))

    def test_restart_inside_starts_own_snapshot_never_spawns_a_second_worker(self):
        self.crashed_and_due()
        with self.assertRaises(ValueError):
            self.controller.start()   # Its snapshot restarts the worker; Start must not add another.
        self.assertEqual(self.spawned(), 2)
        view = self.controller.snapshot()
        self.assertEqual((view['can_start'], view['active'], view['owned']), (False, True, True))

    def test_snapshot_that_restarts_reports_one_live_worker(self):
        self.crashed_and_due()
        view = self.controller.snapshot()
        self.assertEqual(self.spawned(), 2)
        self.assertEqual((view['can_start'], view['active'], view['owned']), (False, True, True))

    def test_start_and_sign_in_refuse_while_the_owned_worker_runs(self):
        self.controller.worker = Child()
        with patch.object(self.controller, 'snapshot', return_value={'can_start': True, 'active': False,
                                                                     'signed_in': False, 'interactive_login_required': True}):
            with self.assertRaises(ValueError):
                self.controller.start()
            with self.assertRaises(ValueError):
                self.controller.sign_in()
        self.assertEqual(self.spawned(), 0)

    def test_pause_cancels_a_due_restart_and_stops_a_restarted_worker(self):
        self.controller.start()
        self.running()
        self.crash()
        self.assertTrue(self.controller.snapshot()['owned'])   # Pause stays enabled while a restart is due.
        self.controller.stop()
        self.now += 400
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 1)
        self.crashed_and_due()
        self.controller.snapshot()
        restarted = self.controller.worker
        self.controller.stop()
        self.assertTrue(restarted.terminated)
        self.now += 400
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 3)

    def test_a_failed_restart_backs_off_instead_of_failing_every_snapshot(self):
        self.crashed_and_due()
        spawn = self.controller.popen
        self.controller.popen = lambda argv, **options: (_ for _ in ()).throw(OSError('no python'))
        view = self.controller.snapshot()
        self.assertEqual(view['label'], 'Restarting')
        self.now += 5
        self.controller.snapshot()
        self.controller.popen = spawn
        self.now += 5
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 1)   # The next try waits for the longer delay.
        self.now += 60
        self.controller.snapshot()
        self.assertEqual(self.spawned(), 2)

    def test_installer_starts_the_desktop_at_logon_and_uninstall_removes_it(self):
        root = Path(__file__).resolve().parents[1] / 'apps/teams-assistant/installer'
        install = (root / 'Install.ps1').read_text(encoding='utf-8')
        self.assertIn("Register-ScheduledTask -TaskName 'Utopia Teams Desktop'", install)
        self.assertIn('-Trigger (New-ScheduledTaskTrigger -AtLogOn -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name))',
                      install)
        self.assertIn("Utopia Teams Desktop", (root / 'Uninstall.ps1').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
