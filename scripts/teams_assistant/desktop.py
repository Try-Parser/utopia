"""Native desktop companion; importing this module does not require a display.

All Tk operations run on the main thread. The controller (desktop_controller.py) owns bounded private
filesystem reads and fixed child commands on one background queue, never a model or Graph request.
The Companion is composed from mixins: on-screen scene (desktop_scene.py), the Reply behavior tab
(desktop_settings.py) and the connection activation window (onboarding.py).
"""
import argparse
import math
import os
from pathlib import Path
import queue
import sys
import time

from .state import StateError
from .desktop_visuals import (ICON, SCREEN_MARGIN, SpeechBalloon, TRANSPARENT, double_click_interval,
                              initial_character_position, inset, monitor_workarea)
from .desktop_presence import CompanionPresence, PointerGesture
from .desktop_diagnostics import active_history_row, display_sender, retry_reason, retry_time, retrying_generation
from .desktop_interaction import PanelWheelRouter, history_position, restore_history_position
from .desktop_learning import learning_error
from .desktop_org_import import add_profile_import
from .desktop_controller import ControllerQueue, DesktopController, channel_access_message, companion_style
from .desktop_scene import CompanionScene
from .desktop_voice import VoiceTalk
from .desktop_settings import ReplyBehaviorTab, BehaviorDraft, chat_login_active
from .onboarding import ConnectionActivation
from .characters import character_code, character_picker, load_pose, POSES


ROOT = Path(__file__).resolve().parents[2]
ASSET = ROOT / 'apps' / 'teams-assistant' / 'assets' / 'chibi.png'
LOGO = ASSET.with_name('logo.png')
APP_USER_MODEL_ID = 'Utopia.TeamsChibiAssistant'


def private_root():
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'Utopia' / 'teams-assistant'


def set_taskbar_identity():
    """Give Windows a fixed app identity before creating any companion windows."""
    if os.name != 'nt':
        return False
    import ctypes
    try:
        shell = ctypes.WinDLL('shell32', use_last_error=True)
        identify = shell.SetCurrentProcessExplicitAppUserModelID
        identify.argtypes = (ctypes.c_wchar_p,)
        identify.restype = ctypes.c_long
        return identify(APP_USER_MODEL_ID) == 0
    except (AttributeError, OSError):
        return False


def native_alarm_notification(alarm):
    """Owner alert for a guarded native run that changed protected state; the reply was held."""
    if alarm.get('held') is False:
        names = ', '.join(Path(path).name for path in alarm.get('paths', [])[:5]) or 'saved memory'
        return ('Saved memory changed during a local agent run: ' + names + '. The assistant will not use these notes; '
                'your own sessions still load them, so please review them.')
    kinds = ', '.join(kind.replace('_', ' ') for kind in alarm.get('kinds', [])[:4]) or 'protected state changed'
    return 'Local agent safety alarm: ' + kinds + '. Its reply was held for your review; see the native audit.'


def message_notification(row, send_mode='auto'):
    """Describe durable/local work state without claiming an unsent reply succeeded."""
    name = display_sender(row.get('sender_name'))
    state = row['raw_state']
    person = ' to '+name if name else ''
    if row.get('action') == 'react':
        if state == 'sent':
            return ('I reacted to '+name+'’s message.' if name else 'A reaction was added.')
        if state == 'prepared': return 'A reaction'+person+' is ready.'
        if state == 'sending': return 'I’m adding a reaction'+person+'.'
    if retrying_generation(row):
        reason, at = retry_reason(row.get('last_error')), retry_time(row.get('next_attempt'))
        return ('I couldn’t answer '+(name or 'this message')+' yet'+(': '+reason if reason else '')+'.'
                +(' Retrying at '+at+'.' if at else ' I’ll retry automatically.'))
    if state == 'queued':
        return ('Hey, '+name+' messaged you.' if name else 'A new message arrived.')+' It’s waiting to be checked.'
    if state == 'generating':
        activity = 'I’m checking it and preparing a draft.' if send_mode == 'draft' else 'I’m checking it and will reply.'
        return ('Hey, '+name+' messaged you.' if name else 'A new message arrived.')+' '+activity
    if state == 'prepared' and row.get('progress_state') in ('sending', 'uncertain'):
        return 'A progress message has an unknown delivery result. The final reply is held. See History.'
    if state == 'prepared':
        return 'A reply'+person+' is ready and waiting to send.'
    if state == 'sending':
        return 'I’m sending a reply'+person+'.'
    if state == 'sent':
        return ('I replied to '+name+'.' if name else 'A reply was sent.')+' Open History to read the conversation.'
    if state == 'uncertain':
        return 'A reply'+person+' has an unknown delivery result. I won’t resend it blindly. See History.'
    if state == 'rejected':
        # Owner-only: a withheld or rejected message never leaves the coworker in silence without the owner knowing.
        reason = retry_reason(row.get('last_error'))
        return ('I didn’t reply to '+(name or 'a message')+(': '+reason if reason else '')+'. Nothing was sent. See History.')
    return None


def load_character_images(tk, style, scale):
    images, assets, loaded = {}, {}, {}
    for pose in POSES:
        try:
            image, asset = load_pose(tk, character_code(style), pose,
                                     (218 if style == 'classic' else 238)*scale, originals=loaded)
            images[pose] = clean_character_photo(image)
            assets[pose] = asset
        except (OSError, ValueError, tk.TclError):
            pass
    if 'idle' not in images:
        try:
            image, asset = load_pose(tk, 'classic', 'idle', 218*scale)
            images['idle'], assets['idle'] = clean_character_photo(image), asset
        except (OSError, ValueError, tk.TclError):
            if images:
                images['idle'] = next(iter(images.values()))
                assets['idle'] = next(iter(assets.values()))
    measured = {}
    bounds = {}
    for pose, image in images.items():
        if str(image) not in measured: measured[str(image)] = photo_visible_bounds(image)
        bounds[pose] = measured[str(image)]
    return images, assets, bounds


def photo_visible_bounds(image):
    """Find nontransparent image edges once at load; no image mutation or dependency."""
    width, height = image.width(), image.height()
    top = next((y for y in range(height) if any(not image.transparency_get(x, y) for x in range(width))), None)
    if top is None:
        return (0, 0, width, height)
    bottom = next(y for y in range(height-1, top-1, -1)
                  if any(not image.transparency_get(x, y) for x in range(width)))+1
    left = next(x for x in range(width)
                if any(not image.transparency_get(x, y) for y in range(top, bottom)))
    right = next(x for x in range(width-1, left-1, -1)
                 if any(not image.transparency_get(x, y) for y in range(top, bottom)))+1
    return left, top, right, bottom


def clean_character_photo(image):
    """Hide tiny disconnected PNG residue at display size, leaving body pixels intact.

    Windows color-key transparency exposes faint alpha islands as dark dots.
    Eight-way connectivity preserves diagonal hair strands; only islands of at
    most four pixels are hidden, and the largest component is always retained.
    This runs once per pose, before bounds measurement, never per animation tick.
    """
    width, height = image.width(), image.height()
    remaining = {(x, y) for y in range(height) for x in range(width)
                 if not image.transparency_get(x, y)}
    components = []
    while remaining:
        first = remaining.pop()
        component, pending = [first], [first]
        while pending:
            x, y = pending.pop()
            for dx, dy in ((-1,-1),(0,-1),(1,-1),(-1,0),(1,0),(-1,1),(0,1),(1,1)):
                neighbor = (x+dx, y+dy)
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    component.append(neighbor)
                    pending.append(neighbor)
        components.append(component)
    main = max(components, key=len, default=None)
    for component in components:
        if component is not main and len(component) <= 4:
            for x, y in component:
                image.transparency_set(x, y, True)
    return image


class Companion(CompanionScene, ReplyBehaviorTab, ConnectionActivation, VoiceTalk):
    def __init__(self, root, controller, presence=None, clock=time.monotonic, resume_replies=False):
        # Tk stays on this thread; the background queue never touches widgets.
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk, self.root = tk, ttk, root
        root.minsize(1, 1)
        self.clock = clock
        self.presence = presence or CompanionPresence(clock=clock)
        self.queue = ControllerQueue(controller)
        self.events = queue.Queue()
        self.view = None
        self.drag = None
        self.hidden = False
        self.quitting = False
        self.pending = True
        self.resume_requested = bool(resume_replies)
        self.history_signature = None
        self.last_history_event = None
        self.history_seen = False
        self.settings_loaded = False
        self.behavior_loading = False
        self.behavior_draft = BehaviorDraft()
        self.panel = None
        self.setup_window = None
        self.diagnostics_signature = None
        self.activation_window = None
        self.activation_close_job = None
        self.activation_signature = None
        self.animation_job = self.presence_job = self.fade_job = self.poke_job = self.hover_job = None
        self.alpha_renderer = self.alpha_job = None
        self.alpha_assets = {}
        self.menu_posted = False
        self.animation_started = clock()
        self.notice_started, self.reduced_motion = None, False
        self.suppress_poke_until = 0
        self.poke_delay = double_click_interval() + 40
        self.scale = max(1, min(root.winfo_fpixels('1i') / 96, 2))
        self.character_anchor = (121*self.scale, 157*self.scale)
        self.gesture = PointerGesture(threshold=6*self.scale)
        root.title('Teams companion')
        self.logo_image = None
        try:
            logo = tk.PhotoImage(file=str(LOGO))
            self.logo_image = logo.subsample(max(1, math.ceil(max(logo.width(), logo.height())/64)))
            root.iconphoto(True, self.logo_image)
        except tk.TclError:
            pass
        if os.name == 'nt':
            try:
                root.iconbitmap(default=str(ICON))
            except tk.TclError:
                pass  # Keep the PNG or system icon if ICO loading is unavailable.
        root.configure(bg=TRANSPARENT)
        root.overrideredirect(True)
        root.attributes('-topmost', True)
        if os.name == 'nt':
            root.wm_attributes('-transparentcolor', TRANSPARENT)
        root.protocol('WM_DELETE_WINDOW', self.hide)
        root.bind('<Escape>', lambda event: self.hide())
        root.bind('<Control-h>', lambda event: self.show_panel('History'))
        root.bind('<Control-comma>', lambda event: self.show_panel('Settings'))
        root.bind('<Shift-F10>', self._show_menu)
        root.bind('<Tab>', self._focus_more)
        root.bind('<Button-3>', self._show_menu)
        width, height = int(380*self.scale), int(280*self.scale)
        self.character = tk.Canvas(root, bg=TRANSPARENT, highlightthickness=0, bd=0,
                                   width=width, height=height)
        self.character.pack(fill='both', expand=True)
        try: initial_config = controller._config()
        except (OSError, ValueError): initial_config = {}
        self.companion_style = companion_style(initial_config)
        self.images, self.alpha_assets, self.image_bounds = load_character_images(tk, self.companion_style, self.scale)
        self.asset_missing = not self.images
        self.current_pose = 'idle'
        self.image = self.images.get('idle')
        if self.image:
            self.character_item = self.character.create_image(*self.character_anchor, image=self.image)
        else:
            self.character_item = self.character.create_text(*self.character_anchor,
                text='(•ᴗ•)', fill='#8b76bb', font=('Segoe UI', 36))
        self.busy_item = self.character.create_text(self.character_anchor[0], self.character_anchor[1]+111*self.scale,
            text='', fill='#695586', font=('Segoe UI', 12, 'bold'))
        self.character.bind('<ButtonPress-1>', self._drag_start)
        self.character.bind('<B1-Motion>', self._drag_move)
        self.character.bind('<ButtonRelease-1>', self._drag_release)
        self.character.bind('<Double-Button-1>', self._double_click)
        # Normal desktop presence is character-only. A small contextual badge
        # appears on hover/focus; status belongs in the temporary notification.
        self.history_button = self.dock = None
        self.status = tk.Label(root, text='Loading')  # Internal status, never mapped.
        size = int(28*self.scale)
        self.more_button = tk.Canvas(root, name='more_options', width=size, height=size,
            bg=TRANSPARENT, highlightthickness=0, bd=0, takefocus=True, cursor='hand2')
        self.badge_outline = self.more_button.create_oval(1, 1, size-1, size-1,
            fill='#292b45', outline='#8b7cae', width=1)
        self.more_button.create_text(size/2, size/2-2*self.scale, text='⋯',
            fill='#ffffff', font=('Segoe UI', 13, 'bold'))
        self.more_button.bind('<Button-1>', self._show_menu)
        self.more_button.bind('<Return>', self._show_menu)
        self.more_button.bind('<space>', self._show_menu)
        self.more_button.bind('<Enter>', self._hover_enter)
        self.more_button.bind('<Leave>', self._hover_leave)
        self.more_button.bind('<FocusIn>', self._badge_focus_in)
        self.more_button.bind('<FocusOut>', self._badge_focus_out)
        self.character.bind('<Enter>', self._hover_changed)
        self.character.bind('<Motion>', self._hover_changed)
        self.character.bind('<Leave>', self._hover_leave)
        self.menu = tk.Menu(root, tearoff=False)
        self.menu.add_command(label='Talk', command=self._show_talk)
        self.menu.add_command(label='History    Ctrl+H', command=lambda: self.show_panel('History'))
        self.menu.add_command(label='Settings    Ctrl+,', command=lambda: self.show_panel('Settings'))
        self.menu.add_command(label='Hide    Esc', command=self.hide)
        self.menu.add_separator()
        self.menu.add_command(label='Quit', command=self.quit)
        self.menu.bind('<Unmap>', self._menu_closed)
        self.notification_window = tk.Toplevel(root)
        self.notification_window.withdraw()
        self.notification_window.overrideredirect(True)
        self.notification_window.configure(bg=TRANSPARENT)
        self.notification_window.attributes('-topmost', True)
        if os.name == 'nt':
            self.notification_window.wm_attributes('-transparentcolor', TRANSPARENT)
        self.bubble = SpeechBalloon(self.notification_window, self.scale)
        self.bubble.pack(fill='both', expand=True)
        self.bubble.canvas.bind('<ButtonPress-1>', self._drag_start)
        self.bubble.canvas.bind('<B1-Motion>', self._drag_move)
        self.bubble.canvas.bind('<ButtonRelease-1>', self._drag_release)
        workarea = monitor_workarea(0, 0, (0, 0, root.winfo_screenwidth(), root.winfo_screenheight()))
        initial_x, initial_y = initial_character_position(self._visual_bounds(), inset(workarea, int(SCREEN_MARGIN*self.scale)))
        root.geometry(f'{width}x{height}+{initial_x}+{initial_y}')
        root.bind('<Configure>', self._root_configured)
        self.tray = None
        if os.name == 'nt':
            from .desktop_tray import WindowsTray
            self.tray = WindowsTray(self.events, icon_path=ICON)
            self.tray.start()
        self.queue.submit()
        root.bind('<Map>', self._mapped)
        root.bind('<Unmap>', self._unmapped)
        root.bind('<Destroy>', self._destroy_alpha, add='+')
        self._start_animation()
        self._presence_tick()
        root.after(100, self._drain)
        root.after(3000, self._refresh)
        self._start_voice()   # Saying the assistant's name works before the panel is ever opened.
        root.after_idle(self._initialize_alpha)

    def _initialize_alpha(self):
        if self.quitting or not self.alpha_assets:
            return
        from .desktop_alpha import create_layered_character
        self.alpha_renderer = create_layered_character(self.root, self.alpha_assets, clean_character_photo)
        self._request_alpha_frame()

    def _apply_companion_style(self, style):
        if style == self.companion_style:
            return
        images, assets, bounds = load_character_images(self.tk, style, self.scale)
        if not images:
            return
        self._close_alpha()
        self.companion_style = style
        self.images, self.alpha_assets, self.image_bounds = images, assets, bounds
        self.image = images.get(self.current_pose, images['idle'])
        self.character.itemconfigure(self.character_item, image=self.image)
        self._keep_character_visible()
        self.root.after_idle(self._initialize_alpha)

    def _request_alpha_frame(self):
        if (getattr(self, 'alpha_renderer', None) is not None and self.alpha_job is None
                and not self.hidden and not self.quitting):
            self.alpha_job = self.root.after_idle(self._render_alpha)

    def _render_alpha(self):
        self.alpha_job = None
        renderer = self.alpha_renderer
        if renderer is None or self.hidden or self.quitting:
            return
        button = self.more_button
        badge = ((button.winfo_x(), button.winfo_y(), button.winfo_width(), button.winfo_height())
                 if button.winfo_ismapped() else None)
        text = self.character.itemcget(self.busy_item, 'text')
        try:
            presented = renderer.present(self.current_pose,
                (self.root.winfo_width(), self.root.winfo_height()),
                tuple(self.character.coords(self.character_item)), badge=badge,
                busy=min(3, len(text.split())), busy_anchor=tuple(self.character.coords(self.busy_item)),
                scale=self.scale, focused=self.root.focus_get() == button)
        except (OSError, ValueError, RuntimeError):
            presented = False
        if not presented:
            self._close_alpha()
            self.root.wm_attributes('-transparentcolor', TRANSPARENT)
            self.character.itemconfigure(self.character_item, image=self.image)

    def _close_alpha(self):
        renderer = getattr(self, 'alpha_renderer', None)
        self.alpha_renderer = None
        if getattr(self, 'alpha_job', None) is not None:
            self.root.after_cancel(self.alpha_job)
            self.alpha_job = None
        if renderer is not None:
            renderer.close()

    def _destroy_alpha(self, event):
        if event.widget == self.root:
            self._close_alpha()

    def _show_menu(self, event=None):
        self.presence.activity()
        self._show_hover_badge()
        self.root.update_idletasks()
        x = self.more_button.winfo_rootx()
        y = self.more_button.winfo_rooty()+self.more_button.winfo_height()
        if event is not None and getattr(event, 'num', None) == 3:
            x, y = event.x_root, event.y_root
        self.menu_posted = True
        try:
            self.menu.tk_popup(x, y)
        finally:
            self.menu.grab_release()
        return 'break'

    def _focus_more(self, event=None):
        self._show_hover_badge()
        self.root.update_idletasks()
        self.more_button.focus_set()
        return 'break'

    def hide(self):
        self.hidden = True
        self._stop_visuals()
        if self.panel:
            self.panel.withdraw()
        if self.tray and self.tray.available:
            self.root.withdraw()
        else:
            self.root.overrideredirect(False)
            self.root.iconify()

    def show(self):
        self.hidden = False
        self.presence.activity()
        self.root.deiconify()
        self.root.overrideredirect(True)
        self.root.lift()
        self.root.focus_force()
        self._start_animation()
        self._presence_tick()

    def _notify(self, text, key):
        self.presence.notify(text, key)
        self._sync_presence()

    def _command(self, command, payload=None):
        self.presence.activity()
        if self.queue.submit(command, payload):
            self.pending = True
            self.status.configure(text='Working…')
            if command == 'start':
                self._show_activation()
            return True
        message = ('This window is closing. The action was not started.' if self.queue.closed else
                   'Another app action is pending. This action was not started; try again when it finishes.')
        self.status.configure(text='Action not queued')
        if hasattr(self, 'settings_message'):
            self.settings_message.configure(text=message)
        if hasattr(self, 'behavior_message'):
            self.behavior_message.configure(text=message)
        self._notify(message, ('command-not-queued', command))
        return False

    def _refresh(self):
        if not self.pending and not self.quitting:
            self.pending = self.queue.submit()
        if not self.quitting:
            self.root.after(3000, self._refresh)

    def _drain(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event == 'show':
                    self.show()
                elif event == 'hide':
                    self.hide()
                elif event == 'quit':
                    self.quit()
                elif event == 'tray_error':
                    self.show()
                    self._notify('The tray icon is unavailable. Hide will minimize to your taskbar.', 'tray-error')
        except queue.Empty:
            pass
        try:
            while True:
                kind, value = self.queue.results.get_nowait()
                self.pending = False
                if kind == 'quit':
                    self.queue.closed = True
                    if self.tray:
                        self.tray.stop()
                    self._close_alpha()
                    self.root.destroy()
                    return
                if kind == 'behavior_saved':
                    self.behavior_draft.saved(value['signature'], value['revision'], value['registration'])
                    if self.view:
                        self.view = {**self.view, 'behavior_revision': value['revision'],
                            'behavior_registration': value['registration'],
                            'settings': {**self.view['settings'], 'reply_behavior': value['preferences']}}
                    self._render_behavior_state()
                elif kind == 'learning_review':
                    self._show_learning_review(value)
                elif kind == 'behavior_error':
                    self.behavior_draft.failed(value)
                    self._render_behavior_state()
                elif kind in ('error', 'settings_error'):
                    if kind == 'settings_error':
                        self.behavior_draft.failed(value)
                        self._render_behavior_state()
                    self.quitting = False
                    self.status.configure(text='Needs attention')
                    self._activation_error(value)
                    self._notify(value, ('error', value))
                    learning_error(self, value)
                    self._start_animation()
                    self._presence_tick()
                    if self.panel:
                        self.settings_message.configure(text=value)
                else:
                    self._render(value)
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def _render(self, view):
        self.view = view
        if hasattr(self, 'companion_style'):
            self._apply_companion_style(view['settings'].get('companion_style', self.companion_style))
        if getattr(self,'settings_loaded',False) and 'companion_style' in self.settings:
            self.settings['companion_style'].set(view['settings']['companion_style'])
        self._update_activation(view)
        if self.reduced_motion != view['settings'].get('reduced_motion', False):
            self._set_motion(view['settings'].get('reduced_motion', False))
        self.status.configure(text=view['label'])
        bubble = view['error'] or view['bubble']
        history = view['history']
        working_row = active_history_row(history) if view['active'] else None
        row = working_row or next((item for item in history if item['raw_state'] != 'ignored'), None)
        event = (row['key'], row['raw_state'], row.get('progress_state')) if row else None
        fresh_event = self.history_seen and event != self.last_history_event
        if fresh_event and row:
            self.notice_started = self.clock()
            if row['raw_state'] in ('sent', 'rejected'):
                bubble = message_notification(row)
                if self.hidden and self.tray:
                    self.tray.notify(bubble)
        self.last_history_event = event
        self.history_seen = True
        busy = self._busy()
        self.presence.set_busy(busy)
        if working_row:
            bubble = message_notification(working_row, view['settings'].get('send_mode', 'auto')) or bubble
        elif row and row['raw_state'] in ('uncertain', 'prepared'):
            bubble = message_notification(row) or bubble
        alarm = view.get('native_alarm')
        if alarm and alarm['id'] != getattr(self, 'native_alarm_seen', None):
            self.native_alarm_seen = alarm['id']
            if isinstance(alarm.get('at'), (int, float)) and self.clock() - alarm['at'] < 86400:
                bubble = native_alarm_notification(alarm)
                if self.hidden and self.tray:
                    self.tray.notify(bubble)
        if self.asset_missing:
            bubble += '\nCharacter image unavailable.'
        self._notify(bubble, (view['label'], view['error'], event, busy))
        if self.reduced_motion:
            self.character.itemconfigure(self.busy_item, text='• • •' if busy else '')
            self._request_alpha_frame()
        if self.panel:
            self.start_button.configure(state='normal' if view['can_start'] else 'disabled')
            self.pause_button.configure(state='normal' if view['owned'] else 'disabled')
            locked = view['active'] or view['login_active']
            signed_in = view.get('signed_in', False) and not view.get('interactive_login_required', True)
            self.signin_button.configure(text='Signing in…' if view['login_active'] and not view.get('channel_login_active') else 'Signed in' if signed_in else 'Sign in to Microsoft',
                                         state='disabled' if locked or signed_in else 'normal')
            self.reconnect_button.configure(state='disabled' if locked else 'normal')
            self.auth_note.configure(text='Microsoft sign-in is saved on this PC. Reconnect if permission was revoked.' if signed_in else
                                     'Sign in to Microsoft to connect this registration.')
            if hasattr(self,'channel_signin_button'):
                channel_access=view.get('channel_access',{})
                channel_ready=channel_access.get('state')=='ready'
                self.channel_signin_button.configure(
                    text='Waiting for channel sign-in…' if view.get('channel_login_active') else
                         'Channel access saved' if channel_ready else 'Enable channel access',
                    state='disabled' if view['login_active'] or not signed_in or channel_ready else 'normal')
                self.channel_auth_note.configure(text=channel_access_message(channel_access,view.get('channel_discovery')))
                if hasattr(self,'connection_channel_button'):
                    self.connection_channel_button.configure(
                        text=self.channel_signin_button['text'],state=self.channel_signin_button['state'])
                    self.connection_channel_note.configure(text=channel_access_message(channel_access,view.get('channel_discovery')))
            self.save_button.configure(state='disabled' if locked or self.behavior_draft.saving else 'normal')
            if hasattr(self, 'setup_button'):
                self.setup_button.configure(state='disabled' if locked else 'normal')
            self.connection_note.configure(text=('Pause replies before changing the app IDs or relay settings. Optional channel access can be enabled while chats keep running.' if view['active'] else
                'Choose automatic relay, or enter a public HTTPS URL.' if not view['ready'] else
                'Start creates a temporary secure relay in automatic mode. Its address changes on restart; it has no uptime guarantee.'
                if view['settings']['mode'] == 'automatic' else 'Your own relay is configured. Start checks sign-in and connects Teams.'))
            self.provider_note.configure(text=view['provider_note'])
            if not self.settings_loaded:
                for key, variable in self.settings.items():
                    value = view['settings'][key]
                    variable.set(value)
                self._load_behavior(view['settings']['reply_behavior'], view.get('work_folders_fallback', []))
                self.settings_loaded = True
            elif (not self.behavior_draft.saving and not self.behavior_draft.dirty(self._behavior_signature())
                    and (self.behavior_draft.revision != view.get('behavior_revision')
                         or self.behavior_draft.registration != view.get('behavior_registration'))):
                self._load_behavior(view['settings']['reply_behavior'], view.get('work_folders_fallback', []))
            self._render_behavior_state()
            diagnostics = view.get('diagnostics', 'Connection details are not available yet.')
            if diagnostics != self.diagnostics_signature:
                self.diagnostics_signature = diagnostics
                scroll = self.connection_text.yview()
                self.connection_text.configure(state='normal')
                self.connection_text.delete('1.0', 'end')
                self.connection_text.insert('end', diagnostics)
                self.connection_text.configure(state='disabled')
                self.connection_text.yview_moveto(scroll[0])
            signature = tuple((r['key'], r['state'], r['question'], r['reply']) for r in history)
            if signature != self.history_signature:
                self.history_signature = signature
                position = history_position(self.history, getattr(self, 'history_marks', {}))
                self.history.configure(state='normal')
                self.history.delete('1.0', 'end')
                for mark in getattr(self, 'history_marks', {}).values():
                    self.history.mark_unset(mark)
                self.history_marks = {}
                if not history:
                    self.history.insert('end', 'No conversations yet.\n\nOnce connected, new eligible Teams messages and replies appear here. Previous Teams messages are not imported.\n')
                for row in history:
                    mark = 'history-row-' + str(len(self.history_marks))
                    self.history.mark_set(mark, 'end-1c')
                    self.history.mark_gravity(mark, 'left')
                    self.history_marks[row['key']] = mark
                    self.history.insert('end', f"{row['created']}  ·  {row['state']}  ·  {row['provider'] or 'Provider pending'}\n", 'meta')
                    self.history.insert('end', 'Message\n', 'label')
                    self.history.insert('end', (row['question'] or 'Message content expired.') + '\n\n')
                    self.history.insert('end', 'Reaction\n' if row.get('action') == 'react' else 'Reply\n', 'label')
                    self.history.insert('end', (row['reply'] or 'No final reply yet.') + '\n\n' + '─'*35 + '\n\n')
                self.history.configure(state='disabled')
                restore_history_position(self.history, position, self.history_marks)
        self._resume_if_requested(view)

    def _resume_if_requested(self, view):
        if not self.resume_requested:
            return
        self.resume_requested = False
        if view['can_start'] and not view['active'] and not chat_login_active(view):
            self._command('resume')   # Starts only when the owner did not press Pause before this restart.

    def show_panel(self, tab):
        self.presence.activity()
        self.menu.unpost()
        if not self.panel:
            self._make_panel()
        self._position_history_panel()
        self.panel.deiconify()
        self.tabs.select({'History': self.history_tab, 'Connection': self.connection_tab,
                          'Reply behavior': self.behavior_tab}.get(tab, self.settings_tab))
        self.panel.lift()
        self.tabs.focus_set()
        if self.view:
            self._render(self.view)

    def _fit_companion(self):
        # The mascot footprint is fixed; only the independent notification resizes.
        self._anchor_notification()

    def _make_panel(self):
        from tkinter.scrolledtext import ScrolledText
        tk, ttk = self.tk, self.ttk
        self.panel = tk.Toplevel(self.root)
        self.panel.withdraw()
        self.panel.title('Teams companion · Talk, history and settings')
        if os.name == 'nt':
            try:
                self.panel.iconbitmap(str(ICON))
            except tk.TclError:
                pass
        self.panel.protocol('WM_DELETE_WINDOW', self.panel.withdraw)
        self.panel.bind('<Escape>', lambda event: self.panel.withdraw())
        self.tabs = ttk.Notebook(self.panel)
        self.tabs.pack(fill='both', expand=True, padx=12, pady=12)
        self._make_voice_bar()   # Above the tabs: 'Hold to talk' and its status line.
        self.history_tab, self.settings_tab = ttk.Frame(self.tabs), ttk.Frame(self.tabs, padding=16)
        self.tabs.add(self.history_tab, text='History')
        self.tabs.add(self.settings_tab, text='Settings')
        self.connection_tab = ttk.Frame(self.tabs)
        self.tabs.add(self.connection_tab, text='Connection')
        connection_actions = ttk.Frame(self.connection_tab)
        connection_actions.pack(fill='x', padx=8, pady=8)
        ttk.Label(connection_actions, text='Connection progress and recent events', font=('Segoe UI', 10, 'bold')).pack(side='left')
        self.copy_diagnostics_button = ttk.Button(connection_actions, text='Copy diagnostics', command=self.copy_diagnostics)
        self.copy_diagnostics_button.pack(side='right')
        channel_connection=ttk.Frame(self.connection_tab,padding=(8,4))
        channel_connection.pack(fill='x')
        self.connection_channel_note=ttk.Label(channel_connection,text='Checking optional channel access…',wraplength=500)
        self.connection_channel_note.pack(fill='x',pady=(0,4))
        self.connection_channel_button=ttk.Button(channel_connection,text='Enable channel access',
            command=lambda:self._command('channel_sign_in'))
        self.connection_channel_button.pack(anchor='w')
        self.connection_text = ScrolledText(self.connection_tab, wrap='word', font=('Segoe UI', 10),
            padx=12, pady=12, bg='#ffffff', fg='#202339', takefocus=True)
        self.connection_text.pack(fill='both', expand=True)
        self.connection_text.configure(state='disabled')
        self._make_behavior_tab()
        ttk.Label(self.history_tab, text='Recent local conversations · Read only · Select text to copy', wraplength=530).pack(anchor='w', padx=8, pady=8)
        self.history = ScrolledText(self.history_tab, wrap='word', font=('Segoe UI', 10), padx=12, pady=12,
                                    bg='#ffffff', fg='#202339', insertbackground='#202339', takefocus=True)
        self.history.pack(fill='both', expand=True)
        self.history.tag_configure('meta', foreground='#415378', spacing1=6)
        self.history.tag_configure('label', font=('Segoe UI', 10, 'bold'))
        self.history.configure(state='disabled')
        settings_canvas = self.settings_canvas = tk.Canvas(self.settings_tab, highlightthickness=0)
        settings_scroll = ttk.Scrollbar(self.settings_tab, orient='vertical', command=settings_canvas.yview)
        settings_canvas.configure(yscrollcommand=settings_scroll.set)
        settings_scroll.pack(side='right', fill='y')
        settings_canvas.pack(side='left', fill='both', expand=True)
        frame = ttk.Frame(settings_canvas, padding=(0, 0, 8, 12))
        settings_window = settings_canvas.create_window((0, 0), window=frame, anchor='nw')
        frame.bind('<Configure>', lambda event: settings_canvas.configure(scrollregion=settings_canvas.bbox('all')))
        def settings_size(event):
            settings_canvas.itemconfigure(settings_window, width=event.width)
            def fit_labels(parent):
                for child in parent.winfo_children():
                    if child.winfo_class() == 'TLabel':
                        child.configure(wraplength=max(180, event.width-24))
                    fit_labels(child)
            fit_labels(frame)
        settings_canvas.bind('<Configure>', settings_size)
        ttk.Label(frame, text='Microsoft account setup', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
        self.settings = {key: tk.StringVar() for key in ('provider', 'send_mode', 'public_url', 'port', 'client_id', 'tenant_id', 'mode', 'companion_style')}
        self.settings['reduced_motion'] = tk.BooleanVar(value=False)
        self.setup_button = ttk.Button(frame, text='Open setup wizard', command=self._open_setup)
        self.setup_button.pack(anchor='w', pady=(4, 8))
        add_profile_import(self, frame)
        ttk.Label(frame, text='Chibi appearance').pack(anchor='w', pady=(8, 4))
        ttk.Label(frame, text='Choose a companion. Your choice saves immediately and keeps replies connected.').pack(anchor='w')
        characters = ttk.Frame(frame)
        characters.pack(fill='x', pady=(6, 10))
        self.character_previews = character_picker(characters, tk, ttk, self.settings['companion_style'],
                                                   on_select=self._choose_character)
        for key, label in (('client_id', 'Application (client) ID'), ('tenant_id', 'Directory (tenant) ID')):
            ttk.Label(frame, text=label).pack(anchor='w', pady=(12,4))
            ttk.Entry(frame, textvariable=self.settings[key]).pack(fill='x')
        ttk.Label(frame, text='Copy these IDs from Microsoft Entra → App registrations → Overview. Changing them requires sign-in again and keeps each registration’s history separate.', wraplength=520).pack(fill='x', pady=(6,16))
        ttk.Label(frame, text='Teams connection', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
        self.connection_note = ttk.Label(frame, text='Loading…', wraplength=520, justify='left')
        self.connection_note.pack(fill='x', pady=(4, 12))
        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='Start replies', command=lambda: self._command('start'), state='disabled')
        self.start_button.pack(side='left', padx=(0, 6))
        self.pause_button = ttk.Button(actions, text='Pause replies', command=lambda: self._command('pause'), state='disabled')
        self.pause_button.pack(side='left', padx=(0, 6))
        self.signin_button = ttk.Button(actions, text='Sign in to Microsoft', command=lambda: self._command('sign_in'))
        self.signin_button.pack(side='left')
        self.auth_note = ttk.Label(frame, text='Checking saved Microsoft sign-in…', wraplength=520)
        self.auth_note.pack(fill='x', pady=(8, 4))
        self.reconnect_button = ttk.Button(frame, text='Reconnect Microsoft', command=lambda: self._command('reconnect'))
        self.reconnect_button.pack(anchor='w')
        ttk.Label(frame, text='Saved sign-in is checked locally. Start replies checks Microsoft access; reconnect if your access or consent changed.', wraplength=520).pack(fill='x', pady=(4, 0))
        self.channel_signin_button=ttk.Button(frame,text='Enable channel access',
            command=lambda:self._command('channel_sign_in'))
        self.channel_signin_button.pack(anchor='w',pady=(12,4))
        self.channel_auth_note=ttk.Label(frame,text='Checking optional channel access…',wraplength=520,justify='left')
        self.channel_auth_note.pack(fill='x',pady=(0,8))
        ttk.Label(frame, text='Relay setup').pack(anchor='w', pady=(15,4))
        mode = ttk.Combobox(frame, textvariable=self.settings['mode'], values=('automatic','manual'), state='readonly', width=24)
        mode.pack(anchor='w')
        self.relay_options = ttk.Frame(frame)
        self.relay_options.pack(fill='x', pady=(6, 0))
        self.automatic_relay_note = ttk.Label(self.relay_options,
            text='Automatic sets up the secure connection when you Start replies. No Azure subscription or Cloudflare account is needed.', wraplength=520)
        self.manual_relay_frame = ttk.Frame(self.relay_options)
        ttk.Label(self.manual_relay_frame, text='Public HTTPS notification URL').pack(anchor='w', pady=(4, 4))
        self.manual_url_entry = ttk.Entry(self.manual_relay_frame, textvariable=self.settings['public_url'])
        self.manual_url_entry.pack(fill='x')
        ttk.Label(self.manual_relay_frame, text='Use the notification address from a stable relay you already manage.', wraplength=520).pack(fill='x', pady=(6, 0))
        self.settings['mode'].trace_add('write', self._update_relay_fields)
        self._update_relay_fields()
        for key, label, choices in (('provider', 'Local AI provider', ('auto', 'codex', 'claude')),
                                     ('send_mode', 'Reply mode (draft saves without sending)', ('auto', 'draft'))):
            ttk.Label(frame, text=label).pack(anchor='w', pady=(15, 4))
            ttk.Combobox(frame, textvariable=self.settings[key], values=choices, state='readonly', width=24).pack(anchor='w')
        self.provider_note = ttk.Label(frame, text='', wraplength=520)
        self.provider_note.pack(fill='x', pady=(6, 0))
        advanced_section = ttk.Frame(frame)
        advanced_section.pack(fill='x', pady=(15, 0))
        self.advanced_open = tk.BooleanVar(value=False)
        ttk.Checkbutton(advanced_section, text='Advanced connection settings', variable=self.advanced_open,
                        command=self._update_advanced_fields).pack(anchor='w')
        self.advanced_frame = ttk.Frame(advanced_section)
        ttk.Label(self.advanced_frame, text='Local receiver port').pack(anchor='w', pady=(8, 4))
        self.receiver_port_entry = ttk.Entry(self.advanced_frame, textvariable=self.settings['port'])
        self.receiver_port_entry.pack(fill='x')
        self.save_button = ttk.Button(frame, text='Save settings', command=self._save_settings)
        self.save_button.pack(anchor='w', pady=(16, 4))
        self.settings_message = ttk.Label(frame, text='Changes stay on this PC. Personal files and credentials are protected.', wraplength=520)
        self.settings_message.pack(fill='x', pady=4)
        top = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text='Keep companion above other windows', variable=top,
                        command=lambda: self._set_topmost(bool(top.get()))).pack(anchor='w', pady=8)
        ttk.Label(frame, text='Hide keeps the tray icon available. Quit stops only a worker started by this desktop app.', wraplength=520).pack(fill='x', pady=(8, 0))
        ttk.Checkbutton(frame, text='Reduce animation (applies after Save settings)', variable=self.settings['reduced_motion']).pack(anchor='w',pady=8)
        self.panel_wheel = PanelWheelRouter(self.panel, self._panel_scroll_target)

    def _panel_scroll_target(self):
        selected = self.tabs.select()
        return {str(self.settings_tab): self.settings_canvas,
                str(self.behavior_tab): self.behavior_canvas,
                str(self.history_tab): self.history}.get(selected)

    def _choose_character(self):
        code = character_code(self.settings['companion_style'].get(), strict=True)
        if not self._command('save_character', code):
            self.settings_message.configure(text='Another settings action is pending. Please choose your character again.')

    def _open_setup(self):
        if not self.view or self.view['active'] or self.view.get('login_active'):
            return
        if self.setup_window is not None and self.setup_window.winfo_exists():
            self.setup_window.lift()
            return
        from .onboarding import SetupWizard
        window = self.tk.Toplevel(self.root)
        self.setup_window = window
        controller = DesktopController(self.queue.controller.path)
        def complete(resume_replies):
            controller.close()
            window.destroy()
            self.setup_window = None
            self.settings_loaded = False
            self.queue.submit('start' if resume_replies else 'snapshot')
        SetupWizard(window, controller, complete)

    def _update_relay_fields(self, *args):
        manual = self.settings['mode'].get() == 'manual'
        self.automatic_relay_note.pack_forget()
        self.manual_relay_frame.pack_forget()
        (self.manual_relay_frame if manual else self.automatic_relay_note).pack(fill='x')

    def _update_advanced_fields(self):
        if self.advanced_open.get():
            self.advanced_frame.pack(fill='x')
        else:
            self.advanced_frame.pack_forget()

    def copy_diagnostics(self):
        diagnostics = self.view.get('diagnostics', '') if self.view else ''
        self.root.clipboard_clear()
        self.root.clipboard_append(diagnostics)

    def _set_topmost(self, enabled):
        self.root.attributes('-topmost', enabled)
        self.notification_window.attributes('-topmost', enabled)

    def quit(self):
        if not self.quitting:
            self.quitting = True
            self._stop_visuals()
            self.status.configure(text="Stopping… Replies are off until you open the app again; you'll get a summary of what came in.")
            if not self.queue.submit('quit'):
                self.quitting = False
                self._start_animation()
                self._presence_tick()


def desktop_arguments(argv=None):
    parser = argparse.ArgumentParser(description='Small Teams desktop companion with local conversation history')
    parser.add_argument('--config', type=Path, default=private_root() / 'config.json')
    parser.add_argument('--resume-replies', action='store_true', help='Explicitly resume replies after the desktop opens')
    return parser.parse_args(argv)


def main(argv=None):
    args = desktop_arguments(argv)
    if os.name != 'nt':
        print('The desktop companion requires Windows and Python with Tk.', file=sys.stderr)
        return 1
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
        set_taskbar_identity()
        import tkinter as tk
        from .state import InstanceLock
        from teams_reply import protect_directory
        protect_directory(args.config.parent)
        with InstanceLock(args.config.parent / 'desktop.lock'):
            root = tk.Tk()
            controller = DesktopController(args.config, install_organization=True)
            try:
                from .onboarding import SetupWizard, needs_setup
                try: setup_config = controller._config()
                except FileNotFoundError: setup_config = {}
                def launch(resume_replies):
                    Companion(root, controller, resume_replies=resume_replies)
                if needs_setup(setup_config):
                    SetupWizard(root, controller, launch)
                else:
                    launch(args.resume_replies)
                root.mainloop()
            finally:
                controller.close()
        return 0
    except (OSError, ValueError, RuntimeError, StateError):
        print('Could not open the companion. Check local setup or an already-open companion.', file=sys.stderr)
        return 1
