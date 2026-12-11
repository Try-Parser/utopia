"""The companion on screen: hover badge, placement beside its bubble and panels, animation, presence and drag.

A mixin of desktop.Companion (Tk widgets and state live on the Companion; every call here runs on the Tk thread).
"""
import math

from .desktop_diagnostics import active_history_row
from .desktop_visuals import (BUBBLE_GAP, BUBBLE_MAX_WIDTH, PANEL_MIN_SIZE, SCREEN_MARGIN, clamp_position,
                              clamp_visual_position, inset, layout_scene, monitor_workarea, motion_frame, panel_layout)


class CompanionScene:
    def _show_hover_badge(self):
        self._cancel('hover_job')
        if not self.hidden and not self.quitting:
            self._position_badge()
            # Canvas.lift raises canvas items; use the Tk widget stacking command.
            self.more_button.tk.call('raise', self.more_button._w)

    def _position_badge(self):
        bounds = self._visual_bounds()
        root_x, root_y = self.root.winfo_x(), self.root.winfo_y()
        area = monitor_workarea(root_x+int((bounds[0]+bounds[2])/2), root_y+int((bounds[1]+bounds[3])/2),
            (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        size, gap = int(28*self.scale), int(5*self.scale)
        # The badge sits at the art's top-right shoulder, below the bubble's reserved headroom,
        # so the speech bubble can sit just above the head without covering the controls.
        x = root_x+int(bounds[2])-size-gap
        badge_area = (max(area[0], root_x), max(area[1], root_y),
                      min(area[2], root_x+self.root.winfo_width()),
                      min(area[3], root_y+self.root.winfo_height()))
        x, y = clamp_position(x, root_y+int(bounds[1]+13*self.scale), size, size, badge_area)
        self.more_button.place(x=x-root_x, y=y-root_y)
        self._request_alpha_frame()

    def _pointer_over_character(self):
        x, y = self.root.winfo_pointerxy()
        x -= self.character.winfo_rootx()
        y -= self.character.winfo_rooty()
        bounds = self.character.bbox(self.character_item)
        return bool(bounds and bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3])

    def _pointer_over_badge(self):
        if not self.more_button.winfo_ismapped():
            return False
        x, y = self.root.winfo_pointerxy()
        left, top = self.more_button.winfo_rootx(), self.more_button.winfo_rooty()
        return left <= x <= left+self.more_button.winfo_width() and top <= y <= top+self.more_button.winfo_height()

    def _hover_changed(self, event=None):
        if self._pointer_over_character() or self._pointer_over_badge():
            self._show_hover_badge()
        else:
            self._hover_leave()

    def _hover_enter(self, event=None):
        self._show_hover_badge()

    def _hover_leave(self, event=None):
        if self.hover_job is None and not self.hidden and not self.quitting:
            self.hover_job = self.root.after(150, self._hide_hover_badge)

    def _hide_hover_badge(self):
        self.hover_job = None
        if (self.menu_posted or self.root.focus_get() == self.more_button
                or self._pointer_over_character() or self._pointer_over_badge()):
            return
        self.more_button.place_forget()
        self._request_alpha_frame()

    def _badge_focus_in(self, event=None):
        self.more_button.itemconfigure(self.badge_outline, outline='#d4c2ff', width=2)
        self._show_hover_badge()

    def _badge_focus_out(self, event=None):
        self.more_button.itemconfigure(self.badge_outline, outline='#8b7cae', width=1)
        self._hover_leave()
        self._request_alpha_frame()

    def _menu_closed(self, event=None):
        self.menu_posted = False
        self._hover_leave()

    def _root_configured(self, event):
        if event.widget == self.root:
            if self.more_button.winfo_ismapped():
                self._position_badge()
            self._anchor_notification()
            self._request_alpha_frame()

    def _visual_bounds(self):
        image=getattr(self,'image',None)
        if image is not None:
            # Canvas bbox rounds the animated image position to integer pixels.
            # Measure its resting size directly so panels do not follow that rounding jitter.
            left=self.character_anchor[0]-image.width()/2
            top=self.character_anchor[1]-image.height()/2
            bounds=(left,top,left+image.width(),top+image.height())
        else:
            bounds = self.character.bbox(self.character_item)
            if not bounds:
                return (0, 0, self.root.winfo_width(), self.root.winfo_height())
            x, y = self.character.coords(self.character_item)
            left = bounds[0]-x+self.character_anchor[0]
            top = bounds[1]-y+self.character_anchor[1]
        ink = self.image_bounds.get(self.current_pose, self.image_bounds.get('idle'))
        if ink:
            bounds = (left+ink[0], top+ink[1], left+ink[2], top+ink[3])
        else:
            bounds = (left, top, left+bounds[2]-bounds[0], top+bounds[3]-bounds[1])
        horizontal = math.ceil(1.5*self.scale)
        vertical = math.ceil(13*self.scale)
        return bounds[0]-horizontal, bounds[1]-vertical, bounds[2]+horizontal, bounds[3]+vertical

    def _keep_character_visible(self):
        bounds = self._visual_bounds()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        area = monitor_workarea(x+int((bounds[0]+bounds[2])/2), y+int((bounds[1]+bounds[3])/2),
            (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        target = clamp_visual_position(x, y, bounds, inset(area, int(SCREEN_MARGIN*self.scale)))
        if target != (x, y):
            self.root.geometry(f'+{target[0]}+{target[1]}')

    def _scene_bounds(self):
        """The companion's resting visible bounds and the work area of its monitor."""
        bounds=self._visual_bounds()
        x,y=self.root.winfo_x(),self.root.winfo_y()
        visible=(x+bounds[0],y+bounds[1],x+bounds[2],y+bounds[3])
        area=monitor_workarea((visible[0]+visible[2])/2,(visible[1]+visible[3])/2,
            (0,0,self.root.winfo_screenwidth(),self.root.winfo_screenheight()))
        return visible,area

    def _anchor_notification(self):
        """Lay out the character, its speech bubble and an open connection panel; True when the bubble shows.

        Owner rule (UI overlap audit gate): the three never overlap and all stay inside the work area.
        Re-run on character moves, panel resizes, monitor/work-area changes (presence ticks) and text changes.
        """
        if self.hidden or self.quitting:
            return False
        visible,area=self._scene_bounds()
        gap, margin = int(BUBBLE_GAP*self.scale), int(SCREEN_MARGIN*self.scale)
        width = int(min(BUBBLE_MAX_WIDTH*self.scale, area[2]-area[0]-2*margin))
        self.bubble.configure(width=width, max_height=None)
        natural = self.bubble.required_height()
        panel = self.activation_window
        frame = self._panel_frame() if panel is not None else None
        if frame is not None:
            # Desired client size: the default, or what the user resized it to (a size we did not set).
            current = (panel.winfo_width(), panel.winfo_height()) if panel.winfo_ismapped() else None
            applied=getattr(self,'activation_applied',None)
            if current and applied is not None and min(current) >= 50 and current != applied:
                self.activation_desired = current
            client = getattr(self, 'activation_desired', None) or (int(460*self.scale), int(300*self.scale))
        panel_size = None if frame is None else (client[0]+frame[0]+frame[2], client[1]+frame[1]+frame[3])
        layout = lambda height: layout_scene(visible, (width, height), panel_size, area, gap=gap, margin=margin,
                                             panel_minimum=(int(PANEL_MIN_SIZE[0]*self.scale), int(PANEL_MIN_SIZE[1]*self.scale)))
        presence=getattr(self,'presence',None)
        show_bubble=presence.state()['bubble_visible'] if presence is not None else self.notification_window.winfo_ismapped()
        # A hidden notification must not reserve a phantom gap beside the character.
        scene = layout(natural) if show_bubble else {
            'bubble':None,'bubble_in_panel':False,
            'panel':panel_layout(visible,panel_size,area,gap=gap,margin=margin,
                minimum=(int(PANEL_MIN_SIZE[0]*self.scale),int(PANEL_MIN_SIZE[1]*self.scale))) if panel_size else None}
        if scene['bubble'] is not None and scene['bubble'][3] < natural:
            # A height cap shortens the text; lay out once more at the drawn height.
            self.bubble.configure(width=scene['bubble'][2], max_height=scene['bubble'][3])
            scene = layout(self.bubble.required_height())
        if scene['panel'] is not None:
            x, y, w, h = scene['panel']
            applied = (max(1, w-frame[0]-frame[2]), max(1, h-frame[1]-frame[3]))
            geometry = f'{applied[0]}x{applied[1]}+{x}+{y}'
            if geometry != getattr(self, 'activation_geometry', None):
                self.activation_geometry, self.activation_applied = geometry, applied
                panel.geometry(geometry)
            # A suppressed bubble's words go to the panel's status line instead.
            self.activation_note.configure(text=self.bubble.text if scene['bubble_in_panel'] else '')
        if scene['bubble'] is None:
            self.notification_window.withdraw()
            return False
        x, y, width, height = scene['bubble']
        self.bubble.configure(width=width, tail_side=scene['bubble_side'], tail_x=scene['tail_x'])
        self.notification_window.geometry(f'{width}x{height}+{x}+{y}')
        return True

    def _panel_frame(self, panel=None):
        """(left, top, right, bottom) window decoration around the panel's client area, in pixels."""
        panel = self.activation_window if panel is None else panel
        try:
            left, top = panel.winfo_rootx()-panel.winfo_x(), panel.winfo_rooty()-panel.winfo_y()
        except self.tk.TclError:
            left, top = 0, 0
        if not (0 < left < 40 and 0 < top < 80):
            left, top = int(8*self.scale), int(31*self.scale)      # not mapped yet: Windows frame estimate
        return left, top, left, left

    def _position_history_panel(self):
        """Open beside the companion; retain a user's placement while it remains on this monitor."""
        panel=self.panel
        visible,area=self._scene_bounds()
        margin,gap=int(SCREEN_MARGIN*self.scale),int(BUBBLE_GAP*self.scale)
        frame=self._panel_frame(panel)
        positioned=getattr(self,'history_workarea',None) is not None
        current=(panel.winfo_width(),panel.winfo_height())
        x,y=panel.winfo_x(),panel.winfo_y()
        user_placed=(x,y,*current)!=getattr(self,'history_applied',None)
        if (positioned and self.history_workarea==area and x>=area[0]+margin and y>=area[1]+margin
                and x+current[0]+frame[0]+frame[2]<=area[2]-margin
                and y+current[1]+frame[1]+frame[3]<=area[3]-margin
                and (user_placed or getattr(self,'history_character',None)==visible)):
            return
        client=current if positioned and min(current)>=50 else (int(620*self.scale),int(650*self.scale))
        bubble=None
        if self.notification_window.winfo_ismapped():
            window=self.notification_window
            bx,by=window.winfo_x(),window.winfo_y()
            bubble=(bx,by,bx+window.winfo_width(),by+window.winfo_height())
        outer=(client[0]+frame[0]+frame[2],client[1]+frame[1]+frame[3])
        rect=panel_layout(visible,outer,area,bubble_rect=bubble,gap=gap,margin=margin,
                          minimum=(int(PANEL_MIN_SIZE[0]*self.scale),int(PANEL_MIN_SIZE[1]*self.scale)))
        if rect is None:
            # If the character fills a very small display, keep the controls reachable.
            rect=(area[0]+margin,area[1]+margin,max(1,area[2]-area[0]-2*margin),
                  max(1,area[3]-area[1]-2*margin))
        x,y,width,height=rect
        width=max(1,width-frame[0]-frame[2])
        height=max(1,height-frame[1]-frame[3])
        panel.minsize(min(int(480*self.scale),width),min(int(480*self.scale),height))
        panel.geometry(f'{width}x{height}+{x}+{y}')
        self.history_workarea=area
        self.history_applied=(x,y,width,height)
        self.history_character=visible

    def _position_character(self, offset=(0, 0)):
        x, y = self.character_anchor
        self.character.coords(self.character_item, x+offset[0]*self.scale, y+offset[1]*self.scale)
        self.character.coords(self.busy_item, x, y+111*self.scale)
        self._request_alpha_frame()

    def _mapped(self, event):
        if event.widget == self.root:
            self.hidden = False
            self._start_animation()
            self._presence_tick()

    def _unmapped(self, event):
        if event.widget == self.root:
            self.hidden = True
            self._stop_visuals()

    def _pending_work(self):
        if not (self.view and self.view['active'] and self.view['history']):
            return False
        return active_history_row(self.view['history']) is not None

    def _busy(self):
        return self._pending_work() or bool(self.view and self.view['active'] and (
            self.view.get('label') in ('Starting', 'Working') or self.view.get('connection_busy')))

    def _animate(self):
        self.animation_job = None
        if self.hidden or self.quitting or self.root.state() != 'normal':
            return
        now = self.clock()
        busy = self._busy()
        age = now-self.notice_started if self.notice_started is not None else None
        x, y, dots = motion_frame(now-self.animation_started, busy, age, self.reduced_motion)
        if self.current_pose == 'relax':
            x, y = 0, 0
        self._position_character((x, y))
        self.character.itemconfigure(self.busy_item,
            text=('• • •' if self.reduced_motion else '• '*dots) if busy else '')
        if not self.reduced_motion:
            self.animation_job = self.root.after(50, self._animate)

    def _start_animation(self):
        if self.animation_job is None and not self.hidden and not self.quitting:
            self._animate()

    def _cancel(self, name):
        value = getattr(self, name)
        if value is not None:
            self.root.after_cancel(value)
            setattr(self, name, None)

    def _stop_animation(self):
        self._cancel('animation_job')

    def _stop_visuals(self):
        for name in ('animation_job', 'presence_job', 'fade_job', 'poke_job', 'hover_job'):
            self._cancel(name)
        self.menu_posted = False
        self.menu.unpost()
        self.more_button.place_forget()
        self.notification_window.withdraw()
        self._dismiss_activation()
        if getattr(self, 'alpha_job', None) is not None:
            self.root.after_cancel(self.alpha_job)
            self.alpha_job = None

    def _set_motion(self, reduced):
        self.reduced_motion = bool(reduced)
        self._stop_animation()
        self._cancel('fade_job')
        self._position_character()
        self._start_animation()
        self._sync_presence()

    def _presence_tick(self):
        if self.presence_job is not None or self.hidden or self.quitting:
            return
        self._sync_presence()
        self.presence_job = self.root.after(250, self._presence_next)

    def _presence_next(self):
        self.presence_job = None
        self._presence_tick()

    def _sync_presence(self):
        if self.hidden or self.quitting:
            return
        state = self.presence.state()
        pose = state['pose']
        # Accept both descriptive and asset pose names from the pure controller.
        pose = {'relaxed': 'relax', 'surprised': 'poke'}.get(pose, pose)
        if pose != self.current_pose:
            self.current_pose = pose
            image = self.images.get(pose, self.images.get('idle'))
            if image:
                self.image = image
                self.character.itemconfigure(self.character_item, image=image)
                self._keep_character_visible()
        if state['bubble_visible']:
            self._cancel('fade_job')
            self.notification_window.attributes('-alpha', 1.0)
            self.bubble.configure(text=state['bubble_text'])
            if self._anchor_notification():
                self.notification_window.deiconify()
        elif self.notification_window.state() != 'withdrawn' and self.fade_job is None:
            if self.reduced_motion:
                self.notification_window.withdraw()
            else:
                self._fade_notification(1.0)
        self._request_alpha_frame()

    def _fade_notification(self, alpha):
        self.fade_job = None
        if self.hidden or self.quitting:
            self.notification_window.withdraw()
            return
        if self.presence.state()['bubble_visible']:
            self._sync_presence()
            return
        alpha -= .15
        if alpha <= 0:
            self.notification_window.withdraw()
            self.notification_window.attributes('-alpha', 1.0)
        else:
            self.notification_window.attributes('-alpha', alpha)
            self.fade_job = self.root.after(45, lambda: self._fade_notification(alpha))

    def _drag_start(self, event):
        self.presence.activity()
        self.gesture.begin(event.x_root, event.y_root)
        self.drag = (event.x_root-self.root.winfo_x(), event.y_root-self.root.winfo_y(),
                     event.x_root, event.y_root)

    def _drag_move(self, event):
        if not self.drag:
            return
        self.gesture.move(event.x_root, event.y_root)
        if max(abs(event.x_root-self.drag[2]), abs(event.y_root-self.drag[3])) < 6*self.scale:
            return
        self._cancel('poke_job')
        workarea = monitor_workarea(event.x_root, event.y_root,
            (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        x, y = clamp_visual_position(event.x_root-self.drag[0], event.y_root-self.drag[1],
                                     self._visual_bounds(), inset(workarea, int(SCREEN_MARGIN*self.scale)))
        self.root.geometry(f'+{x}+{y}')
        self._anchor_notification()

    def _drag_release(self, event):
        click = self.gesture.release(event.x_root, event.y_root)
        self.drag = None
        if click and event.widget == self.character and self.clock() >= self.suppress_poke_until:
            self._cancel('poke_job')
            self.poke_job = self.root.after(self.poke_delay, self._poke)

    def _poke(self):
        self.poke_job = None
        if not self.hidden and not self.quitting:
            self.presence.poke()
            self.notice_started = self.clock()
            self._sync_presence()

    def _double_click(self, event):
        self._cancel('poke_job')
        self.suppress_poke_until = self.clock()+self.poke_delay/1000
        self.show_panel('History')
        return 'break'
