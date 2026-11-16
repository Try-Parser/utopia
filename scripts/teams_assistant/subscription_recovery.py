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
