"""Voice on the companion: 'Hold to talk', saying the assistant's name, and the status lines for both.

Tk runs on the main thread only. The speech children, the store write and the answer wait run on their own
threads (voice.py, voice_wake.py); a 150 ms tick drains their events and never blocks on them. The voice runtime
starts with the companion (the name works with the panel closed); the bar's widgets exist once the panel opens.
"""
import os
import queue
import threading

from . import voice
from .voice_wake import DEFAULT_NAME, WakeListener, save_listening, valid_name

RUNNING_LABELS = ('Listening', 'Working')
CHECK_SECONDS = 5
READY = ('Hold the button (or Space) and speak, then let go. The assistant answers aloud and in your Teams chat. '
         'Speech is recognized on this PC; no recording is kept.')
NOT_WINDOWS = 'Voice needs Windows speech, which this PC doesn’t have.'
CHECKING = 'Checking whether voice can be used…'
STOPPED = 'Voice is off because replies are stopped. Choose Start replies in Settings to use it.'
STARTING = 'Voice turns on once replies are running. This takes a moment.'
NO_CHAT = ('Voice is off until you send the assistant one message in Teams from your own account. '
           'Its answers go to that private chat.')
PHASES = {
    'starting': 'Getting the microphone ready… keep holding.',
    'stopping': 'Got it. Working out what you said…',
    'preparing': 'Getting voice ready (one-time download)…',
    'listening': 'Listening… speak now, then let go (up to 30 seconds).',
    'wake': 'Listening… ask your question. I send it when you stop talking.',
    'asked': 'Asked. Waiting for the answer; it also goes to your Teams chat.',
    'speaking': 'Reading the answer aloud. Hold the button to ask something else.',
    'done': 'Answered. The full answer is in your Teams chat and in History.',
    'nothing': 'I didn’t catch anything. Hold the button, speak, then let go.',
    'no_answer': 'The assistant didn’t answer this by voice. History shows why.',
    'still_waiting': 'No answer yet. It will arrive in your Teams chat.',
}
BUSY_PHASES = ('starting', 'listening', 'stopping', 'preparing', 'wake', 'heard', 'asked', 'speaking')
# The name child must not hear these ("Yes?", the question, "On it." and the answer are on the speakers or mic).
PAUSE_PHASES = ('starting', 'listening', 'stopping', 'preparing', 'wake', 'heard', 'speaking')
SAVE_FAILED = 'Couldn’t save this switch. Try again.'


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


def name_settings(view):
    """(assistant name, listen-for-name switch) from the saved reply behavior in the snapshot."""
    behavior = ((view or {}).get('settings') or {}).get('reply_behavior') or {}
    return valid_name(behavior.get('assistant_name', DEFAULT_NAME)), behavior.get('listen_for_name', True) is not False


def wake_label(name, switched_on, enabled, paused, state):
    """The line under the switch; state is the listener's last report ('starting', 'waiting' or an error)."""
    if not switched_on:
        return 'Off. Hold the button to talk.'
    if not enabled:
        return 'Off until voice can be used (see above).'
    if paused:
        return 'Paused while you talk or while the answer is read aloud.'
    if state == 'waiting':
        return 'Waiting for you to say “' + name + '”'
    if state in voice.MESSAGES:
        return voice.MESSAGES[state]
    return 'Starting to listen for “' + name + '”…'


class VoiceTalk:
    """Mixin for the Companion: the voice runtime (from start) and the voice bar above the panel tabs."""

    def _start_voice(self):
        self.voice_session = voice.VoiceSession(lambda: voice.store_path(self.queue.controller.path))
        self.voice_wake = WakeListener()
        self.voice_phase, self.voice_owner_chat, self.voice_checks = 'idle', None, queue.Queue()
        self.voice_checking, self.voice_checked_at, self.voice_note = False, None, ''
        self.voice_hold, self.voice_key_job, self.voice_bar = None, None, None
        self.voice_listen_pending, self.voice_wake_state, self.voice_saves = None, 'starting', queue.Queue()
        self.root.bind('<Destroy>', lambda event: event.widget is self.root and self._stop_voice(), add='+')
        self.root.after(150, self._voice_tick)

    def _stop_voice(self):
        self.voice_wake.close()
        self.voice_session.close()

    def _show_talk(self):
        self.show_panel('History')
        self.voice_button.focus_set()   # Space works at once.

    def _make_voice_bar(self):
        tk, ttk = self.tk, self.ttk
        bar = self.voice_bar = ttk.Frame(self.panel, padding=(12, 10, 12, 0))
        bar.pack(fill='x', before=self.tabs)
        bar.lower(self.tabs)   # Keyboard order follows the screen: the bar comes before the tabs.
        talk = ttk.Frame(bar)
        talk.pack(fill='x')
        self.voice_button = ttk.Button(talk, text='Hold to talk', width=18, state='disabled')
        self.voice_button.pack(side='left', anchor='n', ipady=int(10 * self.scale))
        self.voice_status = ttk.Label(talk, text=CHECKING, wraplength=int(400 * self.scale), justify='left')
        self.voice_status.pack(side='left', fill='x', expand=True, padx=(12, 0))
        name = ttk.Frame(bar)
        name.pack(fill='x', pady=(6, 0))
        self.voice_listen = tk.BooleanVar(value=name_settings(self.view)[1])
        self.voice_switch = ttk.Checkbutton(name, variable=self.voice_listen, command=self._voice_switch_changed,
                                            text='Answer when I say “' + name_settings(self.view)[0] + '”')
        self.voice_switch.pack(side='left')
        self.ttk.Style(self.root).configure('VoiceLink.Toolbutton', foreground='#0b57d0', font=('Segoe UI', 9, 'underline'))
        self.voice_rename = ttk.Button(name, text='Change name', style='VoiceLink.Toolbutton', takefocus=True,
                                       command=self._voice_change_name)
        self.voice_rename.pack(side='left', padx=(8, 0), ipady=int(12 * self.scale))   # 44 px target.
        self.voice_wake_status = ttk.Label(name, text='', wraplength=int(330 * self.scale), justify='left')
        self.voice_wake_status.pack(side='left', fill='x', expand=True, padx=(12, 0))
        for sequence, handler in (('<ButtonPress-1>', lambda event: self._voice_press('mouse')),
                                  ('<ButtonRelease-1>', self._voice_release),
                                  ('<KeyPress-space>', self._voice_key_down), ('<KeyRelease-space>', self._voice_key_up),
                                  ('<Return>', lambda event: 'break'), ('<FocusOut>', self._voice_focus_out)):
            self.voice_button.bind(sequence, handler)
        self._voice_render()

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

    def _voice_change_name(self):
        """Open Reply behavior with the Assistant name field in view and focused, text selected."""
        self.show_panel('Reply behavior')
        self.root.after_idle(self._voice_focus_name)

    def _voice_focus_name(self):
        entry, canvas = self.assistant_name_entry, self.behavior_canvas
        canvas.update_idletasks()
        form = (canvas.winfo_children() or [None])[0]   # The scrolled form is the canvas's only child.
        height = form.winfo_height() if form is not None else 0
        if height > 0:
            offset = entry.winfo_rooty() - form.winfo_rooty() - 40
            canvas.yview_moveto(max(0.0, offset / height))
        entry.focus_set()
        entry.select_range(0, 'end')
        entry.icursor('end')

    def _voice_switch_changed(self):
        on = bool(self.voice_listen.get())
        self.voice_listen_pending = on
        if self.voice_wake_state == 'save_failed':
            self.voice_wake_state = 'starting'

        def save():
            try:
                save_listening(self.queue.controller.path, on)
            except Exception:   # noqa: BLE001  Any write failure: keep the saved value and say so.
                self.voice_saves.put(False)
        threading.Thread(target=save, name='teams-desktop-voice-switch', daemon=True).start()

    def _voice_listening_on(self):
        saved = name_settings(self.view)[1]
        if self.voice_listen_pending is not None and self.voice_listen_pending == saved:
            self.voice_listen_pending = None   # The snapshot now shows the saved value.
        return saved if self.voice_listen_pending is None else self.voice_listen_pending

    def _voice_show(self, phase, note=''):
        self.voice_phase, self.voice_note = phase, note
        self._voice_render()

    def _voice_render(self):
        enabled, reason = voice_readiness(self.view, self.voice_owner_chat, os.name == 'nt')
        name, on = name_settings(self.view)[0], self._voice_listening_on()
        paused = self.voice_phase in PAUSE_PHASES or self.voice_session.listening
        quitting = getattr(self, 'quitting', False)
        self.voice_wake.want(name if on and enabled and not paused and not quitting else None)
        if self.voice_bar is None:
            return
        busy = self.voice_phase in BUSY_PHASES or self.voice_session.listening
        text = self.voice_note or PHASES.get(self.voice_phase, reason)
        if not enabled and not busy:
            text = reason   # A stopped worker or a missing chat is what the owner needs to know first.
        # Enabled while holding even if the worker stops, so letting go still works.
        self.voice_button.state(['!disabled'] if enabled or self.voice_session.listening else ['disabled'])
        wake = SAVE_FAILED if self.voice_wake_state == 'save_failed' else wake_label(
            name, on, enabled, paused, self.voice_wake_state)
        if wake == text == voice.MESSAGES['no_microphone']:   # Say the long hint once, in the line above.
            wake = 'Off until the microphone works (see above).'
        switch = 'Answer when I say “' + name + '”'
        if self.voice_listen.get() != on:
            self.voice_listen.set(on)
        for widget, value in ((self.voice_status, text), (self.voice_wake_status, wake), (self.voice_switch, switch)):
            if widget.cget('text') != value:
                widget.configure(text=value)

    def _voice_tick(self):
        for source, handle in ((self.voice_checks, self._voice_checked), (self.voice_saves, self._voice_saved),
                               (self.voice_wake.events, self._voice_wake_event),
                               (self.voice_session.events, self._voice_event)):
            try:
                while True:
                    handle(source.get_nowait())
            except queue.Empty:
                pass
        now = self.clock()
        if not self.voice_checking and (self.voice_checked_at is None or now - self.voice_checked_at >= CHECK_SECONDS):
            self.voice_checking, self.voice_checked_at = True, now
            threading.Thread(target=self._voice_check, name='teams-desktop-voice-check', daemon=True).start()
        self._voice_render()
        self.root.after(150, self._voice_tick)

    def _voice_checked(self, known):
        self.voice_owner_chat, self.voice_checking = known, False

    def _voice_saved(self, ok):
        if not ok:
            self.voice_listen_pending, self.voice_wake_state = None, 'save_failed'

    def _voice_check(self):
        """Background read: has the worker recorded the owner's private chat? Errors read as 'not yet'."""
        try:
            known = voice.owner_chat_known(voice.store_path(self.queue.controller.path))
        except Exception:   # noqa: BLE001  Any private read failure keeps voice off; never crash the panel.
            known = False
        self.voice_checks.put(known)

    def _voice_wake_event(self, event):
        kind = event[0]
        if kind in ('waiting', 'off'):
            self.voice_wake_state = 'waiting' if kind == 'waiting' else 'starting'
        elif kind == 'error':
            self.voice_wake_state = event[1]
        elif kind == 'wake' and not self.voice_session.listening and self.voice_session.press(wake=True):
            self.presence.activity()   # The session says "Yes?" (the chime only if that fails), then records.
            self._voice_show('wake')
            self._notify(PHASES['wake'], ('voice-wake', self.clock()))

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
        elif event == ('nothing', 'wake'):
            self._voice_show('nothing', 'I didn’t catch a question. Say the name again, then ask.')
        else:
            if kind in ('nothing', 'no_answer', 'still_waiting', 'done'):
                self._voice_button_idle()
            self._voice_show(kind)

    def _voice_button_idle(self):
        self.voice_hold = None
        if self.voice_bar is not None:
            self.voice_button.state(['!pressed'])
            self.voice_button.configure(text='Hold to talk')

