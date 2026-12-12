"""Two answer lanes: a quick reply is never stuck behind a long task run (ADR 0042 amendment, 2026-12-11).

Lane N runs the native (tool) answer, one at a time as before: the browser, the budgets and the guarded run assume
one. Lane Q runs every other answer inference, one at a time, while N is busy: a retained completion's final check,
and the tool-free answer to a message the classifier found needs no local work (needs_execution false). When N is
idle that message takes the normal native path. A private ask and the owner's inbox summary always run on Q, tool-free,
whether or not N is busy (ADR 0055).

The main thread does all SQLite and Graph work: it takes pending rows, classifies them, dispatches the answer and
finishes it (prepare, review, send). A lane thread runs only Assistant._answer, on its own provider copy (lane_copy).
One conversation stays in order through the store: pending() never returns a row while an earlier row of the same
chat or channel is unanswered, and a dispatched row stays 'generating'. A row that needs a busy lane also stays
'generating', its prepared job kept in memory; it is dispatched when the lane frees, or dropped and queued again once
when its row changed meanwhile. Each lane marks its row for the watchdog (on_lane: in-progress:N, in-progress:Q).
"""
from concurrent.futures import Future
import json
import threading

from . import answer_age, owner_inbox

NATIVE, QUICK = 'N', 'Q'


class Pending:
    """One prepared answer: what Assistant._answer needs, built on the main thread before dispatch."""
    def __init__(self, row, history, verdict, provider, inputs, *, progress=None):
        self.row, self.history, self.verdict, self.provider, self.inputs = row, history, verdict, provider, inputs
        self.progress = progress   # Acknowledgement delay in seconds, or None when no progress note is due.
        self.snapshot = None       # (state, updated, question) while it waits for a lane.
        self.ai = None             # The lane's provider copy, taken on the main thread right after _reply pinned it.


class Job:
    def __init__(self, pending, lane, future, destination, question):
        self.pending, self.lane, self.future, self.destination, self.question = pending, lane, future, destination, question
        self.row = pending.row
        self.error = None   # A progress-note failure: the row fails as before once its answer is back.


class Lanes:
    def __init__(self, assistant):
        self.assistant = assistant
        self.jobs = {}       # lane -> Job in flight
        self.waiting = {}    # message key -> Pending that needs a busy lane
        self.changed = threading.Event()

    def busy(self, lane):
        return lane in self.jobs

    def reclaim(self):
        """After store.bind (startup and every reconnect) re-queued all 'generating' rows for crash recovery: a row
        whose answer is still running stays 'generating' unless an edit changed it (it is answered again once the
        running answer ends); a waiting row is prepared again from the queue."""
        self.waiting.clear()
        store = self.assistant.store
        for job in self.jobs.values():
            saved = store.get(job.row['key'])
            if saved is not None and saved['state'] == 'queued' and saved['question'] == job.question:
                store.update(job.row['key'], 'generating')

    def process(self, limit, wait=True):
        """One pass over pending rows; wait=True (tests, replay) returns only when no answer is in flight.

        The live worker passes wait=False and calls again every loop pass, so a long task run never blocks intake,
        quick replies or sends. Rows come from one pending() read per call, as before.
        """
        self._collect()
        self._release()
        flight = {job.row['key'] for job in self.jobs.values()} | set(self.waiting)
        answer_age.ignore_all_too_old(self.assistant)   # Before the oldest-first read, so old rows never crowd out recent ones.
        for row in self.assistant.store.pending(limit):
            if row['key'] not in flight:   # An edit re-queued a row whose answer is still running.
                self._take(row)
        while wait and self.jobs:
            self._wait_any()
            self._collect()
            self._release()
        if self.assistant.learning is not None:
            self.assistant.learning.step()   # After delivery; starts or collects one background pass.

    def _row_step(self, row, step):
        """Run one main-thread step for a row inside the watchdog mark and the row's failure handling."""
        assistant = self.assistant
        try:
            if assistant.before_message is not None:
                assistant.before_message(row['key'])
            step()
        except Exception as error:
            assistant._failed(row, error)
        finally:
            if assistant.after_message is not None:
                assistant.after_message(row['key'])   # The worker's in-progress mark.

    def _take(self, row):
        assistant = self.assistant
        destination = json.loads(row['destination'])

        def step():
            if row['state'] == 'uncertain':
                assistant.reconcile(row, destination)
                assistant._remember_native_learning(row['key'])
            elif answer_age.skip_too_old(assistant, row):
                return   # Queued or retained reply over the age bound.
            elif row['state'] == 'queued' and assistant.delivery.owner_answered(row, destination):
                return   # The owner already answered it in Teams (a prepared row is checked again before its send).
            elif row['state'] == 'queued':
                assistant.store.update(row['key'], 'generating', attempts=row['attempts'] + 1)
                outcome = assistant._reply(row)
                if isinstance(outcome, Pending):
                    outcome.ai = self._lane_ai()   # Before any later row's pin can move the shared selection.
                    self._dispatch(outcome, destination)
                else:
                    assistant._complete(row, destination, outcome)
            else:
                assistant._send(row, destination)
                assistant._remember_native_learning(row['key'])
        self._row_step(row, step)

    def _lane_for(self, pending):
        """(lane, tool_free): N for the native run; Q for a retained completion or the quick tool-free answer.

        A private ask (others' messages, a secret value) and the owner's inbox summary are always tool-free on Q, never
        a native run (ADR 0055); with no tool-free answer available the row is rejected, never sent to N instead.
        """
        if owner_inbox.tool_free_only(pending):
            if not callable(getattr(self.assistant.ai, 'answer_without_tools', None)):
                raise owner_inbox.HeldReply(owner_inbox.QUICK_UNAVAILABLE)
            return QUICK, True
        if pending.row.get('_native_cached_result') is not None:
            return QUICK, False
        if NATIVE in self.jobs and pending.verdict.get('needs_execution') is False and callable(
                getattr(self.assistant.ai, 'answer_without_tools', None)):
            return QUICK, True   # Owner ruling: a quick answer while a task runs, never a second native run.
        return NATIVE, False

    def _dispatch(self, pending, destination):
        lane, tool_free = self._lane_for(pending)
        if lane in self.jobs:
            saved = self.assistant.store.get(pending.row['key'])
            pending.snapshot = (saved['state'], saved['updated'], saved['question'])
            self.waiting[pending.row['key']] = pending   # Stays 'generating'; no re-queue loop.
            return
        self._start(pending, lane, tool_free, destination)

    def _release(self):
        """Dispatch waiting rows whose lane freed, oldest first; drop (and queue once) a row that changed meanwhile."""
        store = self.assistant.store
        for key, pending in list(self.waiting.items()):
            saved = store.get(key)
            if saved is None or (saved['state'], saved['updated'], saved['question']) != pending.snapshot:
                del self.waiting[key]
                if saved is not None and saved['state'] == 'generating':
                    store.update(key, 'queued', next_attempt=0)
                continue
            def dispatch(key=key, pending=pending):   # A refusal from _lane_for gets the row's failure handling.
                lane, tool_free = self._lane_for(pending)
                if lane not in self.jobs:
                    del self.waiting[key]
                    self._start(pending, lane, tool_free, json.loads(pending.row['destination']))
            self._row_step(pending.row, dispatch)

    def _lane_ai(self):
        ai = self.assistant.ai
        return ai.lane_copy() if callable(getattr(ai, 'lane_copy', None)) else ai

    def _start(self, pending, lane, tool_free, destination):
        assistant, row, ai = self.assistant, pending.row, pending.ai
        future = Future()
        job = Job(pending, lane, future, destination, assistant.store.get(row['key'])['question'])

        def run():   # Lane thread: inference only (no SQLite, no Graph).
            try:
                result = assistant._answer(row, pending.history, pending.verdict, pending.provider, **pending.inputs,
                                           ai=ai, tool_free=tool_free)
            except BaseException as error:   # Always resolve, so the main thread never waits on a dead lane.
                future.set_exception(error)
            else:
                future.set_result(result)
            finally:
                self.changed.set()
        if assistant.on_lane is not None:
            assistant.on_lane(lane, row['key'])
        try:
            threading.Thread(target=run, name='teams-lane-' + lane.lower(), daemon=True).start()
        except BaseException:
            if assistant.on_lane is not None:
                assistant.on_lane(lane, None)
            raise
        self.jobs[lane] = job
        if pending.progress is not None:
            try:
                assistant.wait_for(future, pending.progress)
            except TimeoutError:
                if not future.done():
                    try:
                        assistant._send_progress(row, destination, future.done, pending.verdict.get('acknowledgement'))
                    except Exception as error:
                        job.error = error
            except Exception:
                pass   # The answer's own failure is handled once, when the job is collected.

    def _wait_any(self):
        while True:
            self.changed.clear()
            if any(job.future.done() for job in self.jobs.values()):
                return
            self.changed.wait(1)

    def _collect(self):
        """Finish every answer that is back: release its lane, then prepare and send it on the main thread."""
        assistant = self.assistant
        for lane, job in list(self.jobs.items()):
            if not job.future.done():
                continue
            del self.jobs[lane]
            if assistant.on_lane is not None:
                assistant.on_lane(lane, None)
            self._row_step(job.row, lambda job=job: self._finish(job))

    def _finish(self, job):
        saved = self.assistant.store.get(job.row['key'])
        if saved is None or saved['state'] != 'generating' or saved['question'] != job.question:
            return   # Changed while answering (an edit queued it again, a setting or the owner ended it).
        if job.error is not None:
            raise job.error
        self.assistant._complete(job.row, job.destination, job.future.result())
