"""What one answer call produced, returned to its caller and never kept on the provider.

A reply reads only its own run: the result travels with the call, and the owner-only note that explains a failure
rides the raised exception. Two answer lanes therefore never read each other's native flag, tool output or note.
"""
import re

_FAILURE_CODE = re.compile(r' \[code [a-z_]+/[a-z0-9_]+\]\Z')

FIELDS = ('provider', 'native', 'observed', 'note', 'last_proposal_failure', 'tool_free')
DEFAULTS = (None, False, (), None, None, False)
RECONCILE_FAILED = 'Read-only reconciliation could not produce a checked reply.'
FALLBACK_NOTE = 'Tool-free fallback: read-only reconciliation failed; no tools or actions ran.'
_DECISIONS = ('answer', 'general', 'clarify', 'banter', 'blocked')
PROTECTED_CODES = frozenset({'protected_arguments', 'protected_final', 'protected_result'})   # readonly_research.py


class AnswerResult(tuple):
    """Unpacks like the plain tuple it replaces, plus provider, native, observed, note, last_proposal_failure, tool_free."""

    def __new__(cls, items, *, provider=None, native=False, observed=(), note=None, last_proposal_failure=None,
                tool_free=False):
        result = super().__new__(cls, items)
        result.provider = provider if provider in ('codex', 'claude') else None
        result.native = native is True
        result.observed = tuple(observed or ())
        result.note = note if isinstance(note, str) and note else None
        result.last_proposal_failure = last_proposal_failure
        result.tool_free = tool_free is True
        return result


def fields_of(value):
    """A returned value's fields; a plain tuple (a test double or an older override) has the defaults."""
    return {name: getattr(value, name, default) for name, default in zip(FIELDS, DEFAULTS)}


def noted(error, note):
    """Attach the owner-only note to the exception that ends a call; the caller reads it there."""
    error.native_note = note
    return error


def note_of(value):
    """The owner-only note of a result or a raised exception, or None."""
    note = getattr(value, 'note', None) if isinstance(value, AnswerResult) else getattr(value, 'native_note', None)
    return note if isinstance(note, str) and note else None


def with_failure_code(text, error):
    """Append the failure's fixed stage/code enum when it carries a valid one; never exception text or model output."""
    from .provider import _checked_diagnostic   # Import here: provider imports this module.
    diagnostic = _checked_diagnostic(getattr(error, 'diagnostic', None))
    return text + f" [code {diagnostic['stage']}/{diagnostic['code']}]" if diagnostic else text


def without_failure_code(text):
    """A stored failure reason without its code suffix, so repeat counting compares the fixed reason only."""
    return _FAILURE_CODE.sub('', text) if isinstance(text, str) else text


def reconcile_failure(diagnostic):
    """The ProviderError read-only reconciliation raises when it cannot produce a checked reply (fallback eligible)."""
    from .provider import ProviderError
    error = ProviderError(RECONCILE_FAILED, diagnostic=diagnostic)
    error.reconcile_failed = True
    return error


def reconcile_or_tool_free(ai, reconcile, question, history, **inputs):
    """Read-only reconciliation, or the same message answered the tool-free way when reconciliation fails.

    The fallback is answer_without_tools (the lane-Q path): no tools, no actions, no native run, so it is safe while
    prior execution evidence is unresolved; the row then gets the same privacy review and grounding as every reply.
    Only a marked reconciliation failure falls back; a provider outage, a budget wait or credential-looking output
    raises as before. When the fallback also fails, the original failure is raised, so retries are unchanged.
    Withheld credential-looking material (the read-only path's protected codes) and a transport failure never fall back.
    """
    from .provider import ProviderTransportError, ProviderUnavailable, SensitiveOutput, _checked_diagnostic
    try:
        return reconcile()
    except Exception as error:
        diagnostic = _checked_diagnostic(getattr(error, 'diagnostic', None)) or {}
        if (getattr(error, 'reconcile_failed', False) is not True or diagnostic.get('code') in PROTECTED_CODES
                or isinstance(error, (ProviderUnavailable, SensitiveOutput, ProviderTransportError))):
            raise
        failure = error
    try:
        result = ai.answer_without_tools(question, history, **{key: value for key, value in inputs.items() if value})
    except SensitiveOutput:
        raise
    except Exception:
        raise failure from None
    items = tuple(result)
    answer = items[0] if items else None
    if (not isinstance(answer, dict) or answer.get('decision') not in _DECISIONS
            or not isinstance(answer.get('reply'), str) or not answer['reply'].strip()):
        raise failure
    return AnswerResult(items[:2], provider=getattr(result, 'provider', None), tool_free=True,
                        note=with_failure_code(FALLBACK_NOTE, failure))
