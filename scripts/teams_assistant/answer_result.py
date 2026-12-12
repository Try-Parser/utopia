"""What one answer call produced, returned to its caller and never kept on the provider.

A reply reads only its own run: the result travels with the call, and the owner-only note that explains a failure
rides the raised exception. Two answer lanes therefore never read each other's native flag, tool output or note.
"""
import re

_FAILURE_CODE = re.compile(r' \[code [a-z_]+/[a-z0-9_]+\]\Z')

FIELDS = ('provider', 'native', 'observed', 'note', 'last_proposal_failure')
DEFAULTS = (None, False, (), None, None)


class AnswerResult(tuple):
    """Unpacks like the plain tuple it replaces, plus provider, native, observed, note and last_proposal_failure."""

    def __new__(cls, items, *, provider=None, native=False, observed=(), note=None, last_proposal_failure=None):
        result = super().__new__(cls, items)
        result.provider = provider if provider in ('codex', 'claude') else None
        result.native = native is True
        result.observed = tuple(observed or ())
        result.note = note if isinstance(note, str) and note else None
        result.last_proposal_failure = last_proposal_failure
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
