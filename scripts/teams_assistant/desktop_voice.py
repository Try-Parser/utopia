"""'Hold to talk' on the companion panel: a push-to-talk button and its status line.

Tk runs on the main thread only. The speech child, the store write and the answer wait run on the voice
session's own thread (voice.py); this mixin drains its events every 150 ms and never blocks on them.
"""
import os
import queue
import threading

from . import voice

RUNNING_LABELS = ('Listening', 'Working')
CHECK_SECONDS = 5
READY = ('Hold the button (or Space) and speak, then let go. The assistant answers aloud and in your Teams chat. '
         'Speech is recognized on this PC; no recording is kept.')
NOT_WINDOWS = 'Voice needs Windows speech, which this PC doesn’t have.'
CHECKING = 'Checking whether voice can be used…'
STOPPED = 'Voice is off because replies are stopped. Choose Start replies in Settings to use it.'
STARTING = 'Voice turns on when the assistant is listening for messages.'
NO_CHAT = ('Voice is off until you send the assistant one message in Teams from your own account. '
           'Its answers go to that private chat.')
PHASES = {
    'starting': 'Getting the microphone ready… keep holding.',
    'stopping': 'Got it. Working out what you said…',
    'listening': 'Listening… speak now, then let go (up to 30 seconds).',
    'asked': 'Asked. Waiting for the answer; it also goes to your Teams chat.',
    'speaking': 'Reading the answer aloud. Hold the button to ask something else.',
    'done': 'Answered. The full answer is in your Teams chat and in History.',
    'nothing': 'I didn’t catch anything. Hold the button, speak, then let go.',
    'no_answer': 'The assistant didn’t answer this by voice. History shows why.',
    'still_waiting': 'No answer yet. It will arrive in your Teams chat.',
}
BUSY_PHASES = ('starting', 'listening', 'stopping', 'heard', 'asked', 'speaking')


def voice_readiness(view, owner_chat, windows=True):
    """(enabled, reason). Uses the worker's truthful running state from the latest desktop snapshot."""
    if not windows:
        return False, NOT_WINDOWS
    if not isinstance(view, dict):
        return False, CHECKING
    running = view.get('active') is True and view.get('fresh') is True and view.get('label') in RUNNING_LABELS
    if not running:
        return False, STARTING if view.get('active') is True else STOPPED
    if owner_chat is None:
        return False, CHECKING
    if not owner_chat:
        return False, NO_CHAT
    return True, READY


class VoiceTalk:
    """Mixin for the Companion: builds the bar above the panel tabs and keeps it in step with the worker."""

    def _make_voice_bar(self):
        ttk = self.ttk
        self.voice_session = voice.VoiceSession(lambda: voice.store_path(self.queue.controller.path))
        self.voice_phase, self.voice_owner_chat, self.voice_checks = 'idle', None, queue.Queue()
        self.voice_checking, self.voice_checked_at, self.voice_note = False, None, ''
        self.voice_hold, self.voice_key_job = None, None
        bar = self.voice_bar = ttk.Frame(self.panel, padding=(12, 10, 12, 0))
        bar.pack(fill='x', before=self.tabs)
        self.voice_button = ttk.Button(bar, text='Hold to talk', width=18, state='disabled')
        self.voice_button.pack(side='left', anchor='n', ipady=int(10 * self.scale))
        self.voice_status = ttk.Label(bar, text=CHECKING, wraplength=int(400 * self.scale), justify='left')
        self.voice_status.pack(side='left', fill='x', expand=True, padx=(12, 0))
        for sequence, handler in (('<ButtonPress-1>', lambda event: self._voice_press('mouse')),
                                  ('<ButtonRelease-1>', self._voice_release),
                                  ('<KeyPress-space>', self._voice_key_down), ('<KeyRelease-space>', self._voice_key_up),
                                  ('<Return>', lambda event: 'break'), ('<FocusOut>', self._voice_focus_out)):
            self.voice_button.bind(sequence, handler)
        bar.bind('<Destroy>', lambda event: event.widget is bar and self.voice_session.close())
        self.root.after(150, self._voice_tick)

    def _voice_press(self, hold):
        enabled, _ = voice_readiness(self.view, self.voice_owner_chat, os.name == 'nt')
        if enabled and not self.voice_session.listening and self.voice_session.press():
            self.voice_hold = hold
            self.presence.activity()
            self.voice_button.state(['pressed'])
            self.voice_button.configure(text='Let go to ask')
            self._voice_show('starting')
        return 'break'

    def _voice_release(self, event=None):
        if self.voice_hold == 'mouse':   # The pointer grab delivers this release even outside the button.
            self._voice_end_hold()
        return 'break'

    def _voice_key_down(self, event=None):
        if self.voice_key_job is not None:   # Key auto-repeat: the hold goes on.
            self.root.after_cancel(self.voice_key_job)
            self.voice_key_job = None
            return 'break'
        return self._voice_press('key') if self.voice_hold is None else 'break'

    def _voice_key_up(self, event=None):
        if self.voice_hold == 'key' and self.voice_key_job is None:
            self.voice_key_job = self.root.after(80, self._voice_key_released)
        return 'break'

    def _voice_key_released(self):
        self.voice_key_job = None
        self._voice_end_hold()

    def _voice_focus_out(self, event=None):
        if self.voice_hold == 'key':   # No key release arrives once the window loses focus.
            self._voice_end_hold()

    def _voice_end_hold(self, event=None):
        """Let go, Space up or the panel losing focus all end the hold; the question is then worked out."""
        self._voice_button_idle()
        if self.voice_session.listening:
            self.voice_session.release()
            self._voice_show('stopping')

    def _voice_show(self, phase, note=''):
        self.voice_phase, self.voice_note = phase, note
        self._voice_render()

    def _voice_render(self):
        enabled, reason = voice_readiness(self.view, self.voice_owner_chat, os.name == 'nt')
        busy = self.voice_phase in BUSY_PHASES or self.voice_session.listening
        text = self.voice_note or PHASES.get(self.voice_phase, reason)
        if not enabled and not busy:
            text = reason   # A stopped worker or a missing chat is what the owner needs to know first.
        # Enabled while holding even if the worker stops, so letting go still works.
        self.voice_button.state(['!disabled'] if enabled or self.voice_session.listening else ['disabled'])
        if self.voice_status.cget('text') != text:
            self.voice_status.configure(text=text)

    def _voice_tick(self):
        if self.voice_bar is None or not self.voice_bar.winfo_exists():
            return
        try:
            while True:
                self.voice_owner_chat = self.voice_checks.get_nowait()
                self.voice_checking = False
        except queue.Empty:
            pass
        try:
            while True:
                self._voice_event(self.voice_session.events.get_nowait())
        except queue.Empty:
            pass
        now = self.clock()
        if not self.voice_checking and (self.voice_checked_at is None or now - self.voice_checked_at >= CHECK_SECONDS):
            self.voice_checking, self.voice_checked_at = True, now
            threading.Thread(target=self._voice_check, name='teams-desktop-voice-check', daemon=True).start()
        self._voice_render()
        self.root.after(150, self._voice_tick)

    def _voice_check(self):
        """Background read: has the worker recorded the owner's private chat? Errors read as 'not yet'."""
        try:
            known = voice.owner_chat_known(voice.store_path(self.queue.controller.path))
        except Exception:   # noqa: BLE001  Any private read failure keeps voice off; never crash the panel.
            known = False
        self.voice_checks.put(known)

    def _voice_event(self, event):
        kind = event[0]
        if kind == 'listening':
            if self.voice_session.listening:   # Already let go: keep 'stopping'.
                self._voice_show('listening')
        elif kind == 'heard':
            self._voice_button_idle()
            self._voice_show('heard', 'You said: “' + event[1] + '”. Asking the assistant…')
            self._notify('You said: “' + event[1] + '”', ('voice-heard', event[1], self.clock()))
        elif kind == 'answer':
            self._notify(event[1], ('voice-answer', event[1]))
        elif kind == 'error':
            self._voice_button_idle()
            self._voice_show('error', event[1])
        else:
            if kind in ('nothing', 'no_answer', 'still_waiting', 'done'):
                self._voice_button_idle()
            self._voice_show(kind)

    def _voice_button_idle(self):
        self.voice_hold = None
        self.voice_button.state(['!pressed'])
        self.voice_button.configure(text='Hold to talk')
