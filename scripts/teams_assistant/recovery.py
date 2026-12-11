"""Bounded reconnect scheduling and redacted, live desktop progress.

The heartbeat only republishes an immutable snapshot. SQLite and all Graph work
remain on the worker thread; no credentials or upstream exceptions enter events.
"""
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
import threading
import time

PHASES = frozenset(("starting", "sign_in", "receiver", "relay", "subscriptions",
                    "listening", "answering", "disconnected", "reconnecting",
                    "recovering", "authentication_required", "failed", "stopped"))
DELAYS = (5, 15, 30, 60, 120, 300)


def report_timestamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.timestamp() if result.tzinfo else 0
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def fresh_heartbeat(value, started, now):
    at = report_timestamp(value)
    return at > 0 and at >= started and -5 <= now-at <= 120


def process_identity(pid):
    """Return an OS process birth marker, None for a dead PID, or raise if unavailable."""
    if type(pid) is not int or not 0 < pid < 2**31:
        return None
    if os.name == 'nt':
        import _winapi
        import ctypes
        from ctypes import wintypes
        try:
            handle = _winapi.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        except OSError as error:
            if error.winerror == 87:  # No process currently has this ID.
                return None
            raise
        try:
            times = ctypes.WinDLL('kernel32', use_last_error=True).GetProcessTimes
            times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            times.restype = wintypes.BOOL
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not times(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
                raise ctypes.WinError(ctypes.get_last_error())
            if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0:
                return None
            return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
        finally:
            _winapi.CloseHandle(handle)
    if sys.platform.startswith('linux'):
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        try:
            # Field 22 counts ticks since boot. A parenthesized name can contain spaces or ')'.
            fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[-1].split()
        except FileNotFoundError:
            return None
        if len(fields) < 20 or not fields[19].isdigit():
            raise OSError('Process creation time unavailable')
        return None if fields[0] in (b'Z', b'X') else boot + ':' + fields[19].decode('ascii')
    raise OSError('Process identity unavailable on this platform')


class Backoff:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.attempts = 0
        self.next_attempt = 0
        self.last_recovered_at = None

    def fail(self, retry_after=None):
        delay = DELAYS[min(self.attempts, len(DELAYS) - 1)]
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and math.isfinite(retry_after):
            delay = max(delay, retry_after)
        self.attempts += 1
        self.next_attempt = self.clock() + delay
        return delay

    def recovered(self):
        if self.attempts:
            self.last_recovered_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        self.attempts = 0
        self.next_attempt = 0

    def status(self):
        return {"attempts": self.attempts, "next_attempt": self.next_attempt,
                "last_recovered_at": self.last_recovered_at}


class StatusPublisher:
    def __init__(self, root, base, *, clock=time.time, heartbeat=10):
        self.path = Path(root) / "status.json"
        self.base = dict(base)
        self.clock = clock
        self.heartbeat = heartbeat
        self.values = {}
        self.events = []
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = None

    def _stamp(self):
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()

    def _write(self):
        status = {**self.base, **self.values, "at": self._stamp(), "events": list(self.events)}
        temporary = self.path.with_suffix(".new")
        temporary.write_text(json.dumps(status), encoding="utf-8")
        os.replace(temporary, self.path)
        return status

    def publish(self, values=None, *, phase=None):
        if phase is not None and phase not in PHASES:
            raise ValueError("Unsupported connection phase")
        with self.lock:
            self.values.update(values or {})
            if phase is not None:
                if self.values.get("phase") != phase:
                    self.events.append({"at": self._stamp(), "phase": phase})
                    self.events = self.events[-40:]
                self.values["phase"] = phase
            return self._write()

    def __enter__(self):
        def beat():
            while not self.stop.wait(self.heartbeat):
                try:
                    with self.lock:
                        self._write()
                except OSError:
                    pass  # Main-thread publication still surfaces disk failure.
        self.thread = threading.Thread(target=beat, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=2)
