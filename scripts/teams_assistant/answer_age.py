"""Age bound for automatic answers: an old message is never answered in the owner's name.

A delivery store can hold messages that waited for days (a stopped worker, an upgrade).
Answering them late reads as the owner replying now to an old question, so a message is
answered only while its source time is at most MAX_ANSWER_AGE_HOURS old. Rows whose send
may already have happened (sending, uncertain, a recorded send attempt, or a final held
behind an acknowledgement of unknown outcome) are never touched here: they stay held.
"""

from .formatting import timestamp


MAX_ANSWER_AGE_HOURS = 24
TOO_OLD = f'Too old to answer automatically (over {MAX_ANSWER_AGE_HOURS} hours)'


def too_old(created, now):
    """True when `created` is unreadable or more than MAX_ANSWER_AGE_HOURS before `now` (epoch seconds)."""
    try:
        source = timestamp(created).timestamp()
    except (TypeError, ValueError, OverflowError):
        return True
    return now - source > MAX_ANSWER_AGE_HOURS * 3600


def skip_too_old(engine, row):
    """Mark an unsent old message ignored; True when it must not be answered now."""
    if row.get('state') not in ('queued', 'prepared') or row.get('sending_at') is not None:
        return False
    progress = engine.store.progress_get(row['key'])
    if progress and progress['state'] in ('sending', 'uncertain'):
        return False
    if not too_old(row.get('created'), engine.clock()):
        return False
    engine.store.update(row['key'], 'ignored', next_attempt=0, last_error=TOO_OLD)
    return True


def ignore_all_too_old(engine):
    """skip_too_old for every unsent row in one update, so recent rows are not left behind old ones; returns the count."""
    db = engine.store.db
    db.create_function('answer_too_old', 2, too_old)
    with db:
        return db.execute('''UPDATE messages SET state='ignored',next_attempt=0,last_error=?,updated=?
            WHERE state IN ('queued','prepared') AND sending_at IS NULL AND answer_too_old(created,?)
            AND NOT EXISTS (SELECT 1 FROM progress WHERE progress.message_key=messages.key
                AND progress.state IN ('sending','uncertain'))''', (TOO_OLD, engine.store.clock(), engine.clock())).rowcount
