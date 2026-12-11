"""Parent-only decision for a fresh watch after an old unconfirmed creation.

This never declares the previous operation unsuccessful, changes a row, performs
a request, or grants access. The runtime supplies complete fresh observations
and preserves the exact old attempt before releasing a new normal creation.
"""
import math

MIN_UNKNOWN_SECONDS=600
MAX_OBSERVATION_AGE=30


def _number(value):
    return type(value) in (int,float) and math.isfinite(value)


def may_create_fresh(row,observations,now,*,binding_verified,scope_stable):
    if (binding_verified is not True or scope_stable is not True or not isinstance(row,dict)
            or row.get('state') not in ('creating','uncertain') or 'id' not in row or row['id'] is not None
            or not _number(row.get('expires')) or row['expires']!=0 or not _number(row.get('attempted'))
            or row['attempted']<=0 or not _number(now) or now-row['attempted']<MIN_UNKNOWN_SECONDS
            or not isinstance(observations,(list,tuple)) or len(observations)!=2):
        return False
    times=[]
    for observation in observations:
        if (not isinstance(observation,dict) or observation.get('complete') is not True
                or observation.get('owner_verified') is not True
                or type(observation.get('target_matches')) is not int or observation['target_matches']!=0
                or not _number(observation.get('at'))
                or not row['attempted']+MIN_UNKNOWN_SECONDS<=observation['at']<=now
                or now-observation['at']>MAX_OBSERVATION_AGE):
            return False
        times.append(observation['at'])
    return times[0]<times[1]


def judged_row(stored,row,saved):
    """The row the release rule judges, or None when the store no longer holds that unknown attempt.

    A chat unknown is judged exactly as stored. A channel unknown parked by a callback change keeps
    its pre-rotation state in pending_callbacks (`saved`) while discovery marks the stored row
    'rotating'; that one difference is accepted. Any other difference (a retired, renewed or
    re-attempted row) refuses."""
    if stored==row:return stored
    if (isinstance(saved,dict) and stored.get('state')=='rotating' and saved.get('state')==row.get('state')
            and {**stored,'state':row.get('state')}==row):
        return row
    return None


def channel_in_scope(resource,approved,watch):
    """A channel is a current source only while the live approved set lists it (`watch` builds an entry's
    resource). A channel a partial discovery merely holds is not approved, so its unknown stays withheld."""
    for channel in approved if isinstance(approved,(list,tuple)) else ():
        try:
            if watch(channel)==resource:return True
        except (KeyError,TypeError,ValueError):continue
    return False
