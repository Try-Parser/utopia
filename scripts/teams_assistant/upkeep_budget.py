"""Time budget for one pass of notification upkeep, so answering never waits behind it.

Subscription creation and renewal and the missed-message catch-up run on the worker's main thread
before each answering pass. Each Graph call can take seconds, and a mass renewal or a reconnect can
queue dozens. Upkeep therefore stops between calls once the pass budget is spent; the rest stays
due (each loop re-reads what is still due) and continues on the next pass. A started call is never
cut short, so one pass can run past the budget by at most one call.
"""
from time import monotonic

STEP_BUDGET_SECONDS = 2.0


class Budget:
    """A monotonic deadline for one pass; immune to wall-clock steps."""

    def __init__(self, seconds=STEP_BUDGET_SECONDS):
        self.deadline = monotonic() + seconds

    def left(self):
        return monotonic() < self.deadline


def within(budget, items):
    """Yield items while the budget lasts, checking before each one (the first included)."""
    for item in items:
        if not budget.left():
            return
        yield item
