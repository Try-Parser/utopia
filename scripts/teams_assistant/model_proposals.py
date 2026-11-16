"""Pure recovery policy for checked model proposals; never grants tool authority."""
import math
import time


TRANSPORT_CODES = frozenset(('transport_timeout', 'transport_start', 'transport_stdin',
                             'transport_read', 'transport_thread_start'))
FORMAT_CODES = frozenset(('final_json', 'final_shape', 'final_reply_empty',
                          'final_reply_length', 'final_sources_shape'))
HARD_CODES = frozenset(('transport_ownership', 'transport_cleanup', 'output_bounds',
                        'invalid_event', 'forbidden_tool', 'provider_unavailable', 'protected_final',
                        'unknown_evidence', 'missing_evidence', 'invalid_source_semantics',
                        'coordinator_unavailable', 'identity_changed', 'unknown'))


def decision(kind, code, used, verified_empty_tools, cleanup_complete, final_candidate, remaining_seconds):
    """All facts come from trusted parent checks, never a model's recovery request."""
    if (type(kind) is not str or type(code) is not str or type(used) is not int or used != 0
            or any(type(value) is not bool for value in
                   (verified_empty_tools, cleanup_complete, final_candidate))
            or type(remaining_seconds) not in (int, float)
            or not math.isfinite(remaining_seconds) or remaining_seconds <= 0
            or verified_empty_tools is not True):
        return 'fail'
    if kind == 'transport' and code in TRANSPORT_CODES and cleanup_complete:
        return 'repeat_same_inference'
    if kind == 'readonly_final' and code in FORMAT_CODES and final_candidate:
        return 'final_only_correction'
    return 'fail'


class RecoveryBudget:
    """One recovery across one admitted attempt, using its original monotonic deadline.

    A separate normal engine attempt still consumes its ordinary existing run quota.
    This object never restarts a native job or releases an execution barrier.
    """
    def __init__(self, seconds, *, clock=time.monotonic):
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError('Invalid model proposal budget.')
        self.clock = clock
        self.deadline = clock() + seconds
        self.used = 0

    def remaining(self):
        return max(0, self.deadline - self.clock())

    def take(self, kind, code, *, verified_empty_tools=False, cleanup_complete=False, final_candidate=False):
        result = decision(kind, code, self.used, verified_empty_tools, cleanup_complete,
                          final_candidate, self.remaining())
        if result != 'fail':
            self.used = 1
        return result
