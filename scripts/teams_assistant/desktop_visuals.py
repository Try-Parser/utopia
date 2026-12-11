"""Native speech balloon and cosmetic motion; no account or network access."""
import math
import os
from pathlib import Path

from .win32_types import MonitorInfo, MONITOR_INFO_POINTER, Point

ICON = Path(__file__).resolve().parents[2] / 'apps' / 'teams-assistant' / 'assets' / 'logo.ico'


TRANSPARENT = '#010101'


def motion_frame(elapsed, busy=False, notice_age=None, reduced=False):
    """Bounded offsets preserve the character's reserved canvas space."""
    if reduced:
        return (0, 0, 0)
    horizontal = math.sin(elapsed * math.tau / 5.5) * 1.5
    vertical = math.sin(elapsed * math.tau / (2.5 if busy else 3.8)) * 3
    if notice_age is not None and 0 <= notice_age < 1.2:
        vertical -= 10 * math.sin(math.pi * notice_age / 1.2)
    return horizontal, vertical, int(elapsed * 3) % 4


BUBBLE_GAP = 8
SCREEN_MARGIN = 12
BUBBLE_MAX_WIDTH = 324
BUBBLE_MIN_WIDTH = 220
TAIL_HEIGHT = 16


def bubble_layout(character_rect, bubble_size, work_area, *, gap=BUBBLE_GAP, margin=SCREEN_MARGIN, side=None):
    """Place the speech bubble against the character, inside the monitor work area.

    character_rect is the character's highest visible extent (including motion), bubble_size is
    (width, height) including the tail, work_area excludes the taskbar. Returns
    ((x, y, width, height), tail_x, side): the bubble sits ``gap`` above the head, centred on it
    where it fits and shifted inward otherwise, never closer than ``margin`` to an edge and never
    over the character. side is 'bottom' (tail points down at the head) or 'top' (bubble below,
    when there is no room above). Height is capped to the room on the chosen side, so long text
    is shortened rather than pushed off-screen; tail_x is relative to the bubble and follows the shift.
    A given side forces the placement (layout_scene uses it to move the bubble away from a panel).
    """
    left, top, right, bottom = (float(value) for value in character_rect)
    area_left, area_top, area_right, area_bottom = (float(value) for value in work_area)
    width, height = (max(1.0, float(value)) for value in bubble_size)
    width = min(width, max(1.0, area_right - area_left - 2 * margin))
    room_above = top - gap - (area_top + margin)
    room_below = (area_bottom - margin) - (bottom + gap)
    if side not in ('bottom', 'top'):
        side = 'bottom' if room_above >= height or room_above >= room_below else 'top'
    height = max(1.0, min(height, room_above if side == 'bottom' else room_below))
    centre = (left + right) / 2
    x = min(max(centre - width / 2, area_left + margin), area_right - margin - width)
    y = top - gap - height if side == 'bottom' else bottom + gap
    x, y = int(round(x)), int(round(y))
    return (x, y, int(width), int(height)), centre - x, side


PANEL_MIN_SIZE = (280, 160)


def _edges(rect):
    x, y, width, height = rect
    return x, y, x + width, y + height


def _panel_in_strips(obstacle, panel_size, work_area, gap, margin, minimum):
    """The panel beside an obstacle box (character plus bubble): left, above, right, then below.

    Each candidate lives in the free strip on that side of the obstacle, inset by the margin, so it
    is disjoint from the obstacle by construction. The panel shrinks to the strip (never below
    ``minimum``) and hugs the character: bottom-aligned on the left/right, centred above/below.
    """
    left, top, right, bottom = obstacle
    area = (work_area[0] + margin, work_area[1] + margin, work_area[2] - margin, work_area[3] - margin)
    width, height = panel_size
    strips = (('left', (area[0], area[1], left - gap, area[3])), ('above', (area[0], area[1], area[2], top - gap)),
              ('right', (right + gap, area[1], area[2], area[3])), ('below', (area[0], bottom + gap, area[2], area[3])))
    for name, (s_left, s_top, s_right, s_bottom) in strips:
        room_w, room_h = s_right - s_left, s_bottom - s_top
        if room_w < minimum[0] or room_h < minimum[1]:
            continue
        w, h = min(width, room_w), min(height, room_h)
        if name in ('left', 'right'):
            x = s_right - w if name == 'left' else s_left
            y = min(max(bottom - h, s_top), s_bottom - h)
        else:
            x = min(max((left + right) / 2 - w / 2, s_left), s_right - w)
            y = s_bottom - h if name == 'above' else s_top
        return name, (int(x), int(y), int(w), int(h))
    return None, None


def panel_layout(character_rect, panel_size, work_area, *, bubble_rect=None, gap=BUBBLE_GAP,
                 margin=SCREEN_MARGIN, minimum=PANEL_MIN_SIZE):
    """Place a normal panel beside the companion without moving its existing bubble."""
    obstacle=tuple(character_rect)
    if bubble_rect is not None:
        obstacle=(min(obstacle[0],bubble_rect[0]),min(obstacle[1],bubble_rect[1]),
                  max(obstacle[2],bubble_rect[2]),max(obstacle[3],bubble_rect[3]))
    _,panel=_panel_in_strips(obstacle,panel_size,work_area,gap,margin,minimum)
    if panel is None:
        _,panel=_panel_in_strips(obstacle,panel_size,work_area,gap,margin,(1,1))
    return panel


def layout_scene(character_rect, bubble_size, panel_size, work_area, *, gap=BUBBLE_GAP, margin=SCREEN_MARGIN,
                 panel_minimum=PANEL_MIN_SIZE):
    """Character, speech bubble and an open panel: pairwise disjoint and inside the work area.

    Returns {'bubble': (x, y, w, h) or None, 'tail_x', 'bubble_side', 'panel': (x, y, w, h) or None,
    'panel_side', 'bubble_in_panel'}. The bubble keeps its place above the head when the panel fits
    beside both; otherwise it moves to the other side of the character; if the panel still has no
    room, the bubble is suppressed (bubble_in_panel=True: its text belongs in the panel status line).
    With no panel (panel_size None) this is bubble_layout.
    """
    character = tuple(float(value) for value in character_rect)
    first = bubble_layout(character, bubble_size, work_area, gap=gap, margin=margin)
    attempts = [first]
    if panel_size is not None:
        attempts.append(bubble_layout(character, bubble_size, work_area, gap=gap, margin=margin,
                                      side='top' if first[2] == 'bottom' else 'bottom'))
    for bubble, tail_x, side in attempts:
        bubble_edges = _edges(bubble)
        obstacle = (min(character[0], bubble_edges[0]), min(character[1], bubble_edges[1]),
                    max(character[2], bubble_edges[2]), max(character[3], bubble_edges[3]))
        if panel_size is None:
            return {'bubble': bubble, 'tail_x': tail_x, 'bubble_side': side, 'panel': None, 'panel_side': None,
                    'bubble_in_panel': False}
        inside = (bubble_edges[0] >= work_area[0] + margin and bubble_edges[1] >= work_area[1] + margin
                  and bubble_edges[2] <= work_area[2] - margin and bubble_edges[3] <= work_area[3] - margin)
        if rects_overlap(bubble_edges, character) or not inside or bubble[3] < 32:
            continue
        panel_side, panel = _panel_in_strips(obstacle, panel_size, work_area, gap, margin, panel_minimum)
        if panel is not None:
            return {'bubble': bubble, 'tail_x': tail_x, 'bubble_side': side, 'panel': panel, 'panel_side': panel_side,
                    'bubble_in_panel': False}
    panel_side, panel = _panel_in_strips(character, panel_size, work_area, gap, margin, panel_minimum)
    if panel is None:     # tiny screen: the largest free strip, however small, still never overlaps
        panel_side, panel = _panel_in_strips(character, panel_size, work_area, gap, margin, (1, 1))
    return {'bubble': None, 'tail_x': None, 'bubble_side': None, 'panel': panel, 'panel_side': panel_side,
            'bubble_in_panel': True}


def rects_overlap(first, second):
    """True when two (left, top, right, bottom) rectangles share any area."""
    return first[0] < second[2] and second[0] < first[2] and first[1] < second[3] and second[1] < first[3]


class SpeechBalloon:
    """Canvas text measures the balloon, keeping long messages inside its outline."""
    def __init__(self, parent, scale=1):
        import tkinter as tk
        self.scale = scale
        self.text = 'Loading your companion…'
        self.tail_x = None
        self.tail_side = 'bottom'
        self.effective_tail_x = 0
        self.canvas = tk.Canvas(parent, bg=TRANSPARENT, highlightthickness=0, bd=0, height=100)
        self.canvas.bind('<Configure>', self._draw)
        self.body_height = 0
        self.width = None           # layout width; None follows the canvas
        self.max_height = None      # total height cap (body + tail); longer text is shortened
        self.shown_text = self.text

    def pack(self, **options):
        self.canvas.pack(**options)

    def configure(self, **options):
        text = str(options.get('text', self.text))
        tail_x = options.get('tail_x', self.tail_x)
        tail_side = options.get('tail_side', self.tail_side)
        width = options.get('width', self.width)
        max_height = options.get('max_height', self.max_height)
        if tail_side not in ('top', 'bottom'):
            raise ValueError('Balloon tail must point from its top or bottom.')
        if (text, tail_x, tail_side, width, max_height) != (self.text, self.tail_x, self.tail_side, self.width, self.max_height):
            self.text = text
            self.tail_x, self.tail_side, self.width, self.max_height = tail_x, tail_side, width, max_height
            if width is not None:
                self.canvas.configure(width=width)
            self._draw()

    def required_height(self):
        """Total drawn height (body, tail and outline) at the current width and text."""
        return int(self.body_height + TAIL_HEIGHT*self.scale + 3*self.scale)

    def _draw(self, event=None):
        width = self.width if self.width is not None else max(BUBBLE_MIN_WIDTH * self.scale, self.canvas.winfo_width())
        pad, radius, tail = 22*self.scale, 20*self.scale, TAIL_HEIGHT*self.scale
        top_tail = tail if self.tail_side == 'top' else 0
        self.canvas.delete('all')
        # Wrapped at the layout width; under a height cap, whole words are dropped and an ellipsis added.
        words, shown = self.text.split(' '), self.text
        while True:
            text = self.canvas.create_text(pad, pad+top_tail, text=shown, anchor='nw',
                width=width-2*pad, fill='#25324b', font=('Segoe UI', 10), tags='message')
            bounds = self.canvas.bbox(text)
            height = max(64*self.scale, (bounds[3]-bounds[1] if bounds else 30*self.scale) + 2*pad)
            if self.max_height is None or height+tail+3*self.scale <= self.max_height or len(words) <= 1:
                break
            self.canvas.delete(text)
            words = words[:-1]
            shown = ' '.join(words).rstrip(' ,.;:') + '…'
        self.shown_text = shown
        self.body_height = height
        left, top, right, bottom = 3*self.scale, 3*self.scale+top_tail, width-3*self.scale, height+top_tail
        half_tail = 10*self.scale
        tail_x = width/2 if self.tail_x is None else float(self.tail_x)
        tail_x = max(left+radius+half_tail, min(tail_x, right-radius-half_tail))
        self.effective_tail_x = tail_x
        top_edge = ((tail_x-half_tail, top, tail_x, top-tail, tail_x, top-tail, tail_x+half_tail, top)
                    if self.tail_side == 'top' else ())
        bottom_edge = ((tail_x+half_tail, bottom, tail_x, bottom+tail, tail_x, bottom+tail, tail_x-half_tail, bottom)
                       if self.tail_side == 'bottom' else ())
        points = ((left+radius, top) + top_edge +
                  (right-radius, top, right, top, right, top+radius,
                   right, bottom-radius, right, bottom, right-radius, bottom) + bottom_edge +
                  (left+radius, bottom, left, bottom, left, bottom-radius,
                   left, top+radius, left, top))
        # Repeated corner points form rounded shoulders; the tail keeps a crisp
        # tip through local duplicate points rather than a rectangular card.
        shape = self.canvas.create_polygon(points, smooth=True, splinesteps=18,
            fill='#f8f6ff', outline='#b8b0dd', width=max(1,self.scale), tags='balloon')
        self.canvas.tag_lower(shape, text)
        self.canvas.configure(height=height+tail+3*self.scale)


def clamp_position(x, y, width, height, workarea):
    left, top, right, bottom = workarea
    return (max(left, min(int(x), max(left, right - width))),
            max(top, min(int(y), max(top, bottom - height))))


def clamp_visual_position(x, y, bounds, workarea):
    """Keep visible character pixels on-screen while allowing transparent padding off-screen."""
    left, top, right, bottom = workarea
    ink_left, ink_top, ink_right, ink_bottom = bounds
    minimum_x, minimum_y = math.ceil(left-ink_left), math.ceil(top-ink_top)
    maximum_x, maximum_y = math.floor(right-ink_right), math.floor(bottom-ink_bottom)
    return (max(minimum_x, min(int(x), max(minimum_x, maximum_x))),
            max(minimum_y, min(int(y), max(minimum_y, maximum_y))))


def initial_character_position(bounds, workarea):
    """Align visible art, including its motion allowance, above the taskbar."""
    return clamp_visual_position(workarea[2]-bounds[2], workarea[3]-bounds[3], bounds, workarea)


def inset(area, margin):
    """A work area shrunk by a margin on every side (never inverted)."""
    left, top, right, bottom = area
    return (left+margin, top+margin, max(left+margin, right-margin), max(top+margin, bottom-margin))


def double_click_interval():
    """Respect the desktop's click timing before treating a click as a poke."""
    if os.name == 'nt':
        import ctypes
        try:
            user = ctypes.WinDLL('user32', use_last_error=True)
            user.GetDoubleClickTime.argtypes = ()
            user.GetDoubleClickTime.restype = ctypes.c_uint
            interval = int(user.GetDoubleClickTime())
            if interval:
                return interval
        except (AttributeError, OSError):
            pass
    return 500


def monitor_workarea(x, y, fallback):
    if os.name != 'nt':
        return fallback
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.MonitorFromPoint.argtypes = (Point, wintypes.DWORD)
    user.MonitorFromPoint.restype = wintypes.HANDLE
    user.GetMonitorInfoW.argtypes = (wintypes.HANDLE, MONITOR_INFO_POINTER)
    user.GetMonitorInfoW.restype = wintypes.BOOL
    monitor = user.MonitorFromPoint(Point(int(x), int(y)), 2)
    info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
    if monitor and user.GetMonitorInfoW(monitor, ctypes.byref(info)):
        rect = info.work
        return rect.left, rect.top, rect.right, rect.bottom
    return fallback
