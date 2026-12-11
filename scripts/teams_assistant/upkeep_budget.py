"""Time budget for one pass of notification upkeep, so answering never waits behind it.

Subscription creation and renewal and the missed-message catch-up run on the worker's main thread
before each answering pass. Each Graph call can take seconds, and a mass renewal or a reconnect can
queue dozens. Upkeep therefore stops between calls once the pass budget is spent; the rest stays
due (each loop re-reads what is still due) and continues on the next pass. A started call is never
cut short, so one pass can run past the budget by at most one call.
"""
from time import monotonic

STEP_BUDGET_SECONDS = 2.0
# A subscription this close to expiry renews in the current pass whatever the budget: a pass that
# includes a long answering step must never let it lapse (Graph then 404s and the gap's messages are lost).
URGENT_RENEWAL_SECONDS = 1800
# A failing live watch's backoff never pushes its next attempt past this long before its expiry, so the pass after an
# outage ends finds it due (and urgent once a renewal in that pass succeeded) instead of waiting out a long backoff.
LAST_RETRY_SECONDS = 300


class Budget:
    """A monotonic deadline for one pass; immune to wall-clock steps."""

    def __init__(self, seconds=STEP_BUDGET_SECONDS):
        self.deadline = monotonic() + seconds

    def left(self):
        return monotonic() < self.deadline


UPKEEP_ROW = "(lifecycle!='' OR IFNULL(json_extract(destination,'$.kind'),'')='discovery')"


def intake_rows(db, now, budget, limit=100):
    """Due inbox rows, oldest first. Message rows have their own window, so due upkeep (lifecycle, discovery) rows
    can never crowd out a fresh message; upkeep rows are fetched only while the pass has budget left."""
    query = "SELECT * FROM inbox WHERE next_attempt<=? AND {}" + UPKEEP_ROW + " ORDER BY created LIMIT ?"
    rows = db.execute(query.format("NOT "), (now, limit)).fetchall()
    if budget is None or budget.left():
        rows += db.execute(query.format(""), (now, limit)).fetchall()
    return sorted(rows, key=lambda row: row["created"])


def urgent_renewal(now, renewed):
    """A live watch within URGENT_RENEWAL_SECONDS of expiry renews whatever the budget. A failing one does only once a
    renewal in this pass succeeded (`renewed` not empty): an outage keeps each pass bounded, its end lapses nothing."""
    return lambda sub: (sub["state"] == "active" and (bool(renewed) or not sub["failures"])
                        and now < sub["expires"] <= now + URGENT_RENEWAL_SECONDS)


def backoff(failures, expires, now):
    """Doubling retry delay (one minute to one hour), shortened for a live watch to keep its last retry before expiry."""
    delay = min(3600, 60 * 2 ** min(failures, 6))
    return min(delay, max(60, expires - now - LAST_RETRY_SECONDS)) if expires > now else delay


def within(budget, items, exempt=None):
    """Yield items while the budget lasts, checking before each one (the first included); exempt items always."""
    for item in items:
        if (exempt and exempt(item)) or budget.left():
            yield item
