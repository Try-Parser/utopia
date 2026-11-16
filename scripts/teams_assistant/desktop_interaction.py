"""Panel-local wheel delivery and stable reading positions for the companion."""


def _inside(widget, parent):
    while widget is not None:
        if widget is parent:
            return True
        widget = getattr(widget, 'master', None)
    return False


class PanelWheelRouter:
    """Route before widget-class bindings; nested editors retain native scrolling."""
    NATIVE = ('Text', 'Listbox', 'TCombobox', 'Spinbox', 'TSpinbox')
    EVENTS = ('<MouseWheel>', '<Button-4>', '<Button-5>')

    def __init__(self, panel, target):
        self.panel, self.target = panel, target
        self.tag = 'CompanionWheel' + panel._w
        self.last_target, self.remainder = None, 0
        self.windowing = panel.tk.call('tk', 'windowingsystem')
        for sequence in self.EVENTS:
            panel.bind_class(self.tag, sequence, self.wheel)
        self.attach(panel)
        panel.bind('<Map>', self._mapped, add='+')
        panel.bind('<Destroy>', self._destroyed, add='+')

    def attach(self, widget):
        if widget.winfo_toplevel() is not self.panel:
            return
        tags = list(widget.bindtags())
        if self.tag not in tags:
            tags.insert(1, self.tag)
            widget.bindtags(tuple(tags))
        for child in widget.winfo_children():
            self.attach(child)

    def _mapped(self, event):
        if hasattr(event.widget, 'winfo_toplevel'):
            self.attach(event.widget)

    def _destroyed(self, event):
        if event.widget is self.panel:
            for sequence in self.EVENTS:
                self.panel.unbind_class(self.tag, sequence)

    def wheel(self, event):
        target = self.target()
        if target is None:
            return None
        pointed = self.panel.winfo_containing(event.x_root, event.y_root)
        if not _inside(pointed, target.master):
            return None
        native = pointed
        while native is not None and native is not self.panel:
            if native.winfo_class() in self.NATIVE:
                break
            native = getattr(native, 'master', None)
        if native is not None and native is not self.panel and native is not target:
            self.last_target, self.remainder = None, 0
            if event.widget is native:
                return None
            sequence = '<Button-' + str(event.num) + '>' if event.num in (4, 5) else '<MouseWheel>'
            options = {'rootx': event.x_root, 'rooty': event.y_root}
            if sequence == '<MouseWheel>':
                options['delta'] = event.delta
            native.event_generate(sequence, **options)
            return 'break'
        if target is not self.last_target:
            self.last_target, self.remainder = target, 0
        if event.num in (4, 5):
            units = -1 if event.num == 4 else 1
        elif self.windowing == 'aqua':
            units = -int(event.delta)
        else:
            self.remainder += event.delta
            steps = int(self.remainder / 120)
            self.remainder -= steps * 120
            units = -steps
        if units:
            target.yview_scroll(units, 'units')
        return 'break'


def history_position(widget, marks):
    """Anchor to the visible message, independent of rows inserted above it."""
    fraction = widget.yview()[0]
    if fraction <= 0:
        return {'top': True}
    index = widget.index('@0,0')
    previous = None
    for key, mark in marks.items():
        if widget.compare(mark, '<=', index) and (previous is None or widget.compare(mark, '>', previous[1])):
            previous = (key, mark)
    if previous is None:
        return {'fraction': fraction}
    offset = widget.count(previous[1], index, 'chars')
    return {'key': previous[0], 'offset': offset[0] if offset else 0, 'fraction': fraction}


def restore_history_position(widget, position, marks):
    if position.get('top'):
        widget.yview_moveto(0)
    elif position.get('key') in marks:
        index = widget.index(marks[position['key']])
        widget.yview(index + '+' + str(position['offset']) + 'c')
    else:
        widget.yview_moveto(position['fraction'])
