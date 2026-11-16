"""Pure URL and tab ownership boundary; browser implementation has no broader authority."""
import re
from urllib.parse import urlsplit, urlunsplit

from . import org_profile


TOOLS = ('work_browser_open', 'work_browser_snapshot', 'work_browser_click', 'work_browser_fill',
         'work_browser_press_key', 'work_browser_wait', 'work_browser_close')
EFFECT_STATES = frozenset(('none', 'confirmed', 'unknown'))


class WorkBrowserError(ValueError):
    """Fixed public diagnostic, never raw browser/protocol output."""

    def __init__(self, message, *, code='operation_refused', effect_state='none'):
        super().__init__(message)
        self.code = code if code in ('operation_refused', 'operation_unconfirmed', 'observation_failed',
            'navigation_readiness_deadline', 'url_denied', 'owned_target_closed', 'unknown_target_effect',
            'navigation_failed', 'cdp_deadline', 'element_changed', 'protected_control',
            'element_not_visible', 'text_deadline') else 'operation_unconfirmed'
        self.effect_state = effect_state if effect_state in EFFECT_STATES else 'unknown'


def staging_host(host):
    """True for a numbered staging host of the organization profile (exact escaped template, bounded number)."""
    return bool(org_profile.active().staging_host_pattern().fullmatch(host or ''))


def approved_url(value, hosts=None):
    """The normalized URL when it is HTTPS on an approved host: the given exact hosts, or by default the profile's
    console hosts and numbered staging hosts. An empty profile approves nothing."""
    try:
        if not isinstance(value, str) or not 1 <= len(value) <= 2048:
            raise ValueError
        parsed = urlsplit(value)
        admitted = (parsed.hostname in hosts if hosts is not None
                    else org_profile.active().is_work_host(parsed.hostname or ''))
        if (parsed.scheme != 'https' or not admitted or parsed.username or parsed.password
                or parsed.port not in (None, 443) or parsed.fragment or '\\' in value
                or any(ord(c) < 33 or ord(c) > 126 for c in value)):
            raise ValueError
        if any(word in (parsed.path + '?' + parsed.query).lower()
               for word in ('access_token=', 'refresh_token=', 'password=', 'client_secret=', 'authorization=')):
            raise ValueError
        return urlunsplit(('https', parsed.hostname, parsed.path or '/', parsed.query, ''))
    except (ValueError, TypeError):
        raise WorkBrowserError('Browser URL is outside the approved work scope.') from None


def owned_tab(identity, owned):
    if (not isinstance(owned, (set, frozenset)) or type(identity) is not int
            or identity < 0 or identity not in owned):
        raise WorkBrowserError('Only this run\'s own browser tabs may be used.')
    return identity


def element_uid(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+_[0-9]+', value):
        raise WorkBrowserError('Browser element identity is invalid.')
    return value
