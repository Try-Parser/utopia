"""A worker loop that stops advancing exits so the desktop restarts it; a message that stops it twice is held.

The main loop stamps progress before each message, on every loop pass and in the backoff wait. A daemon thread wakes
every 30 s and counts awake time only: each wake adds at most 35 s, so a PC that slept never looks stalled. When the
loop has not advanced for longer than the most bounded work one message can do (the native run limit, eight provider
calls, every delivery's Git limit, plus ten minutes) the worker exits with code 3 and the desktop supervisor restarts
it. The watchdog writes nothing: SQLite rolls back, the vault writes atomically, kill-on-close children end and a
'sending' row becomes 'uncertain' on the next start.

process() marks the message it is working on; a mark left at the next start is an interruption. The second
interruption of the same message holds it for the owner instead of running it again. An owner Pause or Quit is no
interruption: desktop_supervisor.stop_worker removes the mark once the stopped worker has ended.
"""
import os
import sqlite3
import threading
import time

WAKE_SECONDS = 30
MAX_WAKE_CREDIT = 35
SLACK_SECONDS = 600
PROVIDER_CALLS = 8
IN_PROGRESS = 'in-progress'
INTERRUPTED = 'interrupted:'
HELD_AFTER = 2
HELD_REASON = 'Answering stopped twice before it finished, so this message is held for you and not retried'


def stall_limit(config):
    """Seconds of awake time without loop progress before the worker counts as stuck."""
    from .behavior import reply_behavior
    from .native_agent import MAX_DELIVERIES
    from .native_delivery import GIT_TIMEOUT
    behavior = reply_behavior(config)
    native = max(behavior['native_timeout_seconds'], behavior['native_chat_timeout_seconds'])
    provider = config.get('provider_timeout', 120)
    provider = provider if type(provider) in (int, float) and 0 < provider <= 3600 else 120
    return native + PROVIDER_CALLS * provider + MAX_DELIVERIES * GIT_TIMEOUT + SLACK_SECONDS


class LoopWatchdog:
    def __init__(self, limit, *, clock=time.monotonic, exit=os._exit):
        self.limit, self.clock, self.exit = limit, clock, exit
        self.stopped = threading.Event()
        self.advanced = True
        self.awake = 0.0
        self.previous = clock()

    def stamp(self):
        self.advanced = True

    def tick(self):
        """One wake: True when the loop has not advanced for longer than the limit of awake time."""
        now = self.clock()
        credit = min(max(0.0, now - self.previous), MAX_WAKE_CREDIT)   # A long gap between wakes was sleep.
        self.previous = now
        if self.advanced:
            self.advanced, self.awake = False, 0.0
            return False
        self.awake += credit
        return self.awake > self.limit

    def run(self):
        while not self.stopped.wait(WAKE_SECONDS):
            if self.tick():
                self.exit(3)
                return

    def start(self):
        threading.Thread(target=self.run, name='teams-loop-watchdog', daemon=True).start()
        return self

    def stop(self):
        self.stopped.set()


def _meta(store, key, value):
    with store.db:
        if value is None:
            store.db.execute('DELETE FROM metadata WHERE key=?', (key,))
        else:
            store.db.execute('''INSERT INTO metadata(key,value) VALUES (?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value''', (key, value))


def mark(store, key):
    """Best effort, like recover_interrupted: a locked database never stops the loop; retry rules stay as they are."""
    try:
        _meta(store, IN_PROGRESS, key)
    except sqlite3.Error:
        pass


def finished(store):
    try:
        _meta(store, IN_PROGRESS, None)
    except sqlite3.Error:
        pass


def recover_interrupted(store):
    """At worker start: count the interruption of the message that was in progress; hold it at the second."""
    key = store.get_meta(IN_PROGRESS)
    if key is None:
        return None
    raw = store.get_meta(INTERRUPTED + key)
    count = (int(raw) if raw is not None and raw.isdigit() else 0) + 1
    _meta(store, INTERRUPTED + key, str(count))
    _meta(store, IN_PROGRESS, None)   # Not best effort: a mark that cannot be cleared must not be counted again.
    row = store.get(key)
    if count >= HELD_AFTER and row is not None and row['state'] in ('queued', 'generating'):
        store.update(key, 'rejected', next_attempt=0, last_error=HELD_REASON)
    return count
