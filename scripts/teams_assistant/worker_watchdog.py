"""A worker loop that stops advancing exits so the desktop restarts it; a message that stops it twice is held.

The main loop stamps progress before each message, on every loop pass and in the backoff wait. A daemon thread wakes
every 30 s and counts awake time only: each wake adds at most 35 s, so a PC that slept never looks stalled. When the
loop has not advanced for longer than the most bounded work one message can do (the native run limit, eight provider
calls, every delivery's Git limit, plus ten minutes) the worker exits with code 3 and the desktop supervisor restarts
it. The watchdog writes nothing: SQLite rolls back, the vault writes atomically, kill-on-close children end and a
'sending' row becomes 'uncertain' on the next start.

process() marks the message it is working on; a mark left at the next start is an interruption. The second
interruption of the same message holds it for the owner instead of running it again. An owner Pause or Quit is no
interruption: desktop_supervisor.stop_worker removes the marks once the stopped worker has ended.

Answer lanes (lanes.py) run beside the loop, so each lane has its own mark (in-progress:N, in-progress:Q) and its own
watchdog that counts awake time only while the lane is busy: lane N up to stall_limit, lane Q up to quick_limit (its
provider calls only). Each job a lane starts stamps that lane's watchdog (lane_hook), so back-to-back jobs never add up. Residual: a stall exit of one lane, or of the loop, also counts the row the other lane was
answering as interrupted, so that row is held after a second such exit even if it never stalled itself.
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
LANE_MARKS = {'N': IN_PROGRESS + ':N', 'Q': IN_PROGRESS + ':Q'}
MARKS = (IN_PROGRESS, *LANE_MARKS.values())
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
    return native + PROVIDER_CALLS * _provider_timeout(config) + MAX_DELIVERIES * GIT_TIMEOUT + SLACK_SECONDS


def quick_limit(config):
    """Seconds of awake time lane Q may spend on one answer: its provider calls only (no native run, no Git)."""
    return PROVIDER_CALLS * _provider_timeout(config) + SLACK_SECONDS


def _provider_timeout(config):
    provider = config.get('provider_timeout', 120)
    return provider if type(provider) in (int, float) and 0 < provider <= 3600 else 120


class LoopWatchdog:
    def __init__(self, limit, *, clock=time.monotonic, exit=os._exit, idle=None):
        """idle: for a lane, a callable that is True while the lane runs nothing (its time never counts then)."""
        self.limit, self.clock, self.exit, self.idle = limit, clock, exit, idle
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
        if self.advanced or (self.idle is not None and self.idle()):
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


def mark(store, key, lane=None):
    """Best effort, like recover_interrupted: a locked database never stops the loop; retry rules stay as they are."""
    try:
        _meta(store, LANE_MARKS[lane] if lane else IN_PROGRESS, key)
    except sqlite3.Error:
        pass


def finished(store, lane=None):
    try:
        _meta(store, LANE_MARKS[lane] if lane else IN_PROGRESS, None)
    except sqlite3.Error:
        pass


def lane_hook(store, watchdogs):
    """The live worker's on_lane: a started job marks its row and stamps its lane's watchdog; an ended one clears."""
    def on_lane(lane, key):
        if key is None:
            finished(store, lane)
            return
        mark(store, key, lane)
        watchdogs[lane].stamp()
    return on_lane


def recover_interrupted(store):
    """At worker start: count one interruption of each message a mark names (the loop's and both lanes'); hold a
    message at its second. Returns the highest count, or None when nothing was in progress."""
    keys = {mark: store.get_meta(mark) for mark in MARKS}
    counts = []
    for key in dict.fromkeys(key for key in keys.values() if key is not None):   # One count per message.
        raw = store.get_meta(INTERRUPTED + key)
        count = (int(raw) if raw is not None and raw.isdigit() else 0) + 1
        _meta(store, INTERRUPTED + key, str(count))
        counts.append(count)
        row = store.get(key)
        if count >= HELD_AFTER and row is not None and row['state'] in ('queued', 'generating'):
            store.update(key, 'rejected', next_attempt=0, last_error=HELD_REASON)
    for mark, key in keys.items():
        if key is not None:
            _meta(store, mark, None)   # Not best effort: a mark that cannot be cleared must not be counted again.
    return max(counts) if counts else None
