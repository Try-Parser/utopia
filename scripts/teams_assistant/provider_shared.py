"""Provider state every answer lane's LocalAI shares, behind one lock.

Each lane has its own LocalAI (its own provider selection for the message it answers). What one lane learns about a
provider must hold for the other lane too: a cooldown after a failure, the observed credit, the Codex brain policy
check and the repair count. So it lives here, and every read or write takes the lock.
"""
import threading

CREDIT_CACHE_SECONDS = 60
UNKNOWN = {'state': 'unknown', 'resets_at': None}


def epoch(value):
    return value if type(value) in (int, float) and 0 < value < 1e11 else None


class ProviderShared:
    def __init__(self):
        self.lock = threading.RLock()
        self.cooldown = {}        # provider -> monotonic second until which it is unavailable
        self.credit = {}          # observed credit: codex from its app-server probe, claude from rate_limit_event
        self.codex_brain = None   # {'ready', 'note', 'until' (monotonic seconds), 'reported'}
        self.claim_repairs = 0

    def cooling(self, now):
        """Seconds left per provider marked unavailable; expired marks are dropped."""
        with self.lock:
            for name in [name for name, until in self.cooldown.items() if until <= now]:
                del self.cooldown[name]
            return {name: until - now for name, until in self.cooldown.items()}

    def cool(self, provider, until):
        with self.lock:
            self.cooldown[provider] = until

    def record_claude_limit(self, info):
        """Keep the latest Claude rate-limit status; any allowed* status (e.g. allowed_warning) is usable."""
        if not isinstance(info, dict) or not isinstance(info.get('status'), str):
            return
        exhausted = not info['status'].startswith('allowed')
        with self.lock:
            self.credit['claude'] = {'state': 'exhausted' if exhausted else 'available',
                                     'resets_at': epoch(info.get('resetsAt')), 'until': None}

    def credit_state(self, provider, probe, *, now, wall, cooldown, probe_credit):
        """available, unknown or exhausted from real credit state; one probe at a time, every lane reads it.

        probe=False never calls probe_credit (the Codex app-server): a fresh cached result or unknown.
        """
        with self.lock:
            entry = self.credit.get(provider)
            if provider == 'claude':
                if entry and entry['state'] == 'exhausted' and entry['resets_at'] is not None and entry['resets_at'] <= wall:
                    self.credit.pop('claude', None)
                    entry = None
                return dict(entry) if entry else dict(UNKNOWN)
            if entry is None or entry['until'] <= now:
                if not probe:
                    return dict(UNKNOWN)
                try:
                    observed = probe_credit(provider)
                except Exception:
                    observed = None
                if not isinstance(observed, dict) or observed.get('state') not in ('available', 'exhausted', 'unknown'):
                    observed = UNKNOWN
                resets_at = epoch(observed.get('resets_at'))
                hold = CREDIT_CACHE_SECONDS
                if observed['state'] == 'exhausted':
                    # Unavailable until the reported reset or the cooldown, whichever is later.
                    hold = max(cooldown, resets_at - wall if resets_at is not None else 0)
                entry = self.credit[provider] = {'state': observed['state'], 'resets_at': resets_at, 'until': now + hold}
            return {'state': entry['state'], 'resets_at': entry['resets_at']}

    def add_repair(self):
        with self.lock:
            self.claim_repairs += 1

    def take_codex_note(self):
        """The Codex brain check's owner note: given to the first run after each check, then not again."""
        with self.lock:
            brain = self.codex_brain
            if not brain or brain.get('reported') or not brain.get('note'):
                return None
            brain['reported'] = True
            return brain['note']
