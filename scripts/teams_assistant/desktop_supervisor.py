"""Self-healing for the desktop-owned worker: restart a worker that stopped after it was running.

Only a worker this desktop started, that reported running, that the owner still wants (Pause/Quit clear
controller.worker) and with no sign-in open is restarted, after recovery.Backoff delays (5 s .. 5 min).
A worker that exits before it ever ran (lock held, configuration, profile) keeps the existing
'Could not start'. Only the retained Popen handle is ever touched; nothing is killed by PID. While a restart is
due, Pause stays enabled (it cancels the restart); once a restarted worker runs, Start stays disabled (one worker).
_windows_worker identifies a worker by its status-provided PID (no Tk: teams_reply.py imports it too).
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from .recovery import Backoff, report_timestamp

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / 'scripts' / 'teams_reply.py'

RECOVERED_AFTER = 600   # Ten minutes of fresh running resets the restart delays.
PAUSED_FLAG = 'replies_paused_by_owner'   # In the desktop's private folder; only Pause sets it, only Start clears it.


def _paused_flag(controller):
    return controller.path.parent / PAUSED_FLAG


def owner_paused(controller):
    return _paused_flag(controller).is_file()


def clear_owner_pause(controller):
    try:
        _paused_flag(controller).unlink(missing_ok=True)
    except OSError:
        pass  # Start already happened; an unremovable flag only keeps the next automatic resume paused.


def control(controller, command):
    """Queue commands beyond the controller's own: Pause is remembered, a shortcut or logon resume honours it.

    Quit, close and shutdown call stop() and never set the flag; a crash or sleep cannot either.
    """
    if command == 'pause':
        try:
            _paused_flag(controller).write_text('paused\n', encoding='utf-8')
        finally:
            controller.stop()   # Pause always stops replies, and cancels a due restart, even if the flag write failed.
    elif command == 'resume':
        if not owner_paused(controller):
            controller.start()
    elif command == 'files_sign_in':
        from .desktop_files import files_sign_in
        files_sign_in(controller)
    else:
        getattr(controller, command)()


def stop_worker(controller):
    """Pause, Quit and close end the owned worker; an owner stop is never an interruption of its message.

    Only the retained Popen handle is touched. Once a worker that was alive has ended, its in-progress marks (the
    loop's and both answer lanes') are removed (best effort; nothing races a dead worker), so a later crash is that
    message's first interruption.
    """
    worker = controller.worker
    if worker is not None and worker.poll() is None:
        worker.terminate()
        try:
            worker.wait(timeout=8)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait(timeout=5)
        _clear_in_progress(controller)
        _stopped_status(controller, worker.pid)
    controller.worker = None
    controller._close_logs()


def _stopped_status(controller, pid):
    """Jarvis section 0 (a): a terminated worker cannot write its own stop; say stopped, and how, for it.

    Only when status.json still names that worker's pid (L2: a CLI worker may own the file). Best effort.
    """
    from datetime import datetime, timezone
    from .profiles import state_directory
    try:
        path = state_directory(controller.path, controller._config()) / 'status.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
            return False
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or type(value.get('pid')) is not int or value['pid'] != pid:
            return False
        now = datetime.fromtimestamp(controller.clock(), timezone.utc).isoformat()
        value.update(running=False, state='stopped', phase='stopped', at=now, stopped_at=now,
                     stopped_by='pause' if owner_paused(controller) else 'quit')
        temporary = path.with_suffix('.stopping')
        temporary.write_text(json.dumps(value), encoding='utf-8')
        os.replace(temporary, path)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _clear_in_progress(controller):
    from .desktop_learning import _database
    from .worker_watchdog import MARKS
    try:
        db = _database(controller, 'rw')   # The same read-write open as Forget all learning.
        if db is not None:
            with closing(db), db:
                db.execute('DELETE FROM metadata WHERE key IN (%s)' % ','.join('?' * len(MARKS)), MARKS)
    except (OSError, ValueError, sqlite3.Error):
        pass  # The worker is stopped either way; a mark left behind counts one interruption at the next start.


NOT_STARTED = ('Could not start', 'The worker stopped before it was ready. Check the connection and sign-in in Settings.')


class WorkerSupervisor:
    def __init__(self, clock):
        self.clock = clock
        self.backoff = Backoff(clock)
        self.worker = None          # The Popen handle this state describes.
        self.running_since = None   # When that worker reported running (status pid and start time).
        self.restart_at = None
        self.restarts = 0
        self.recovered_at = None

    def _forget(self):
        self.worker, self.running_since, self.restart_at = None, None, None

    def check(self, controller, view, status, other_worker):
        """Called from every snapshot on the controller queue: observe, wait, or restart once due."""
        worker, now = controller.worker, self.clock()
        if worker is None:
            # The owner paused or quit (stop() clears the handle): no restart, delays reset.
            self._forget()
            self.backoff.recovered()
            self.restarts = 0
            return
        if worker is not self.worker:
            self.worker, self.running_since, self.restart_at = worker, None, None
        if worker.poll() is None:
            if (self.running_since is None and isinstance(status, dict) and status.get('pid') == worker.pid
                    and report_timestamp(status.get('started_at')) >= controller.started):
                self.running_since = now
            if self.running_since is not None and now - self.running_since >= RECOVERED_AFTER and self.backoff.attempts:
                self.backoff.recovered()
            if self.restarts and self.running_since is not None:
                self.recovered_at = self.recovered_at or now
                if now - self.recovered_at < RECOVERED_AFTER:
                    view['bubble'] = (view.get('bubble', '') + ' Recovered automatically after an unexpected stop'
                                      + (' (' + str(self.restarts) + ' restarts).' if self.restarts > 1 else '.')).strip()
            return
        controller._close_logs()
        if self.running_since is None:
            if worker.returncode:
                view.update(label=NOT_STARTED[0], bubble=NOT_STARTED[1])
            return
        if controller.login is not None and controller.login.poll() is None or other_worker is not None:
            # Sign-in owns the account now, or another worker holds the lock: never start a second one.
            view.update(label='Replies stopped', bubble='Replies stopped unexpectedly. Press Start replies when ready.')
            return
        if self.restart_at is None:
            self.recovered_at = None
            self.restart_at = now + self.backoff.fail()
        if now < self.restart_at:
            seconds = max(1, round(self.restart_at - now))
            wait = str(seconds) + ' s' if seconds < 60 else str(round(seconds / 60)) + ' min'
            view.update(label='Restarting', bubble='Replies stopped unexpectedly. Restarting in ' + wait + '.',
                        owned=True)   # Pause stays enabled: it cancels the due restart.
            return
        try:
            worker = controller._spawn('run', 'worker-desktop')
        except (OSError, ValueError, subprocess.SubprocessError):
            # The next attempt waits longer instead of failing every snapshot.
            self.restart_at = now + self.backoff.fail()
            view.update(label='Restarting', bubble='Replies could not restart yet. Trying again later.', owned=True)
            return
        controller.started, controller.worker = now, worker
        self.restarts += 1
        self.worker, self.running_since, self.restart_at = worker, None, None
        view.update(label='Restarting', bubble='Restarting replies after an unexpected stop.',
                    can_start=False, active=True, owned=True)


def supervise(controller, view, status, other_worker):
    supervisor = controller.__dict__.setdefault('_supervisor', WorkerSupervisor(controller.clock))
    supervisor.check(controller, view, status, other_worker)


def _windows_worker(pid, config_path):
    """Inspect a status-provided PID, never enumerate/terminate unrelated tasks."""
    if os.name != 'nt' or isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid < 2**31:
        return None
    command = ('$p=Get-CimInstance Win32_Process -Filter "ProcessId=' + str(pid) +
               '"; if($p){$p | Select-Object ProcessId,CommandLine,CreationDate | ConvertTo-Json -Compress}')
    result = subprocess.run(['powershell.exe', '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', command],
                            capture_output=True, text=True, timeout=5,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or len(result.stdout) > 8192:
        return None
    try:
        process = json.loads(result.stdout)
        import ctypes
        from ctypes import wintypes
        shell = ctypes.WinDLL('shell32', use_last_error=True)
        shell.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
        shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel.LocalFree.restype = ctypes.c_void_p
        count = ctypes.c_int()
        argv = shell.CommandLineToArgvW(process['CommandLine'], ctypes.byref(count))
        if not argv:
            return None
        try:
            values = [argv[i] for i in range(count.value)]
        finally:
            kernel.LocalFree(argv)
        if len(values) != 5 or Path(values[0]).name.casefold() not in ('python.exe', 'pythonw.exe'):
            return None
        if Path(values[1]).resolve() != CLI.resolve() or values[2:] != ['--config', str(config_path), 'run']:
            return None
        created = process['CreationDate']
        # Windows PowerShell serializes CIM datetimes as /Date(milliseconds)/.
        if isinstance(created, str) and created.startswith('/Date('):
            started = int(created[6:].split(')')[0].split('+')[0]) / 1000
        else:
            started = report_timestamp(created)
        return started or None
    except (ValueError, KeyError, TypeError, OSError):
        return None
