"""Local-only companion presentation state; no work or delivery side effects."""
from pathlib import Path
import time

from .graph import ApiError, OAuthClient, TokenVault


def read_authentication(config, state_dir):
    """Project cached, registration-bound authentication to safe UI booleans.

    An expired access token can be refreshed by the worker. Reading status does
    not refresh it, contact Microsoft, or prove that remote consent is valid.
    """
    try:
        status = OAuthClient(config, TokenVault(Path(state_dir) / 'tokens.dpapi')).status()
        signed_in = status.get('signed_in') is True and status.get('interactive_login_required') is not True
    except (ApiError, OSError, ValueError, TypeError):
        signed_in = False
    return {'signed_in': signed_in, 'interactive_login_required': not signed_in}


class CompanionPresence:
    """Monotonic notification lifetime independent of periodic UI refreshes."""
    def __init__(self, clock=time.monotonic, idle_after=45, bubble_seconds=7):
        self.clock = clock
        self.idle_after = max(0, float(idle_after))
        self.bubble_seconds = max(0, float(bubble_seconds))
        self.last_activity = self.clock()
        self.busy = False
        self.last_key = object()
        self.text = ''
        self.visible_until = 0
        self.poke_until = 0

    def activity(self):
        self.last_activity = self.clock()

    def set_busy(self, value):
        value = bool(value)
        if value != self.busy:
            self.activity()
            # Finishing work leaves enough time to read the final notification.
            self.visible_until = self.clock() + self.bubble_seconds
        self.busy = value

    def notify(self, text, key):
        if key == self.last_key:
            return
        self.last_key = key
        self.text = str(text)
        self.activity()
        self.visible_until = self.clock() + self.bubble_seconds

    def poke(self):
        self.activity()
        self.poke_until = self.clock() + 1.4

    def state(self):
        now = self.clock()
        poked = now < self.poke_until
        pose = 'poke' if poked else 'idle' if self.busy or now-self.last_activity < self.idle_after else 'relax'
        return {'pose': pose,
                'bubble_visible': poked or bool(self.text) and (self.busy or now < self.visible_until),
                'bubble_text': 'Hey! I’m right here.' if poked else self.text}


class PointerGesture:
    """Any threshold crossing remains a drag even if the pointer returns."""
    def __init__(self, threshold=6):
        self.threshold = max(0, float(threshold))
        self.origin = None
        self.dragged = False

    def begin(self, x, y):
        self.origin = (x, y)
        self.dragged = False

    def move(self, x, y):
        if self.origin is not None:
            dx, dy = x-self.origin[0], y-self.origin[1]
            self.dragged = self.dragged or dx*dx+dy*dy > self.threshold*self.threshold
        return self.dragged

    def release(self, x, y):
        if self.origin is None:
            return False
        self.move(x, y)
        clicked = not self.dragged
        self.origin = None
        return clicked
