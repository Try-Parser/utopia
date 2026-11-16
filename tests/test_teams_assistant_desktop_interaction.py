"""Portable panel-event/controller contracts; the companion Tk lane uses real widgets."""
from pathlib import Path
import queue
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import Companion, ControllerQueue
from teams_assistant.desktop_interaction import PanelWheelRouter


class Widget:
    def __init__(self, panel=None, master=None, kind='TLabel'):
        self.panel, self.master, self.kind = panel or self, master, kind
        self.children, self.tags, self.scrolls, self.generated = [], ('widget', kind, 'panel', 'all'), [], []
        if master: master.children.append(self)
    def winfo_toplevel(self): return self.panel
    def winfo_children(self): return self.children
    def bindtags(self, value=None):
        if value is not None: self.tags = value
        return self.tags
    def winfo_class(self): return self.kind
    def yview_scroll(self, amount, unit): self.scrolls.append((amount, unit))
    def event_generate(self, sequence, **options): self.generated.append((sequence, options))


class Panel(Widget):
    def __init__(self):
        super().__init__()
        self._w, self.pointed, self.handlers, self.bindings = '.synthetic_panel', None, {}, {}
        self.tk = SimpleNamespace(call=lambda *args: 'win32')
    def bind_class(self, tag, sequence, command): self.handlers[sequence] = command
    def unbind_class(self, tag, sequence): self.handlers.pop(sequence, None)
    def bind(self, sequence, command, **options): self.bindings[sequence] = command
    def winfo_containing(self, x, y): return self.pointed
    def wheel(self, widget, delta=0, num='??'):
        sequence = '<Button-' + str(num) + '>' if num in (4, 5) else '<MouseWheel>'
        return self.handlers[sequence](SimpleNamespace(widget=widget, delta=delta, num=num, x_root=1, y_root=1))


class WheelEventContracts(unittest.TestCase):
    def fixture(self):
        panel = Panel(); tab = Widget(panel, panel, 'TFrame'); canvas = Widget(panel, tab, 'Canvas')
        label = Widget(panel, canvas); selected = [canvas]
        router = PanelWheelRouter(panel, lambda: selected[0]); panel.pointed = label
        return panel, tab, canvas, label, selected, router

    def test_settings_child_events_scroll_and_precision_deltas_accumulate(self):
        panel, _, canvas, label, _, _ = self.fixture()
        for _ in range(3): self.assertEqual(panel.wheel(label, -30), 'break')
        self.assertEqual(canvas.scrolls, [])
        panel.wheel(label, -30); panel.wheel(label, 120)
        self.assertEqual(canvas.scrolls, [(1, 'units'), (-1, 'units')])

    def test_changing_tabs_does_not_carry_partial_delta_into_another_view(self):
        panel, tab, canvas, label, selected, _ = self.fixture()
        second = Widget(panel, tab, 'Canvas')
        panel.wheel(label, -60); selected[0] = second; panel.pointed = second
        panel.wheel(second, -60)
        self.assertEqual(canvas.scrolls, []); self.assertEqual(second.scrolls, [])
        panel.wheel(second, -60)
        self.assertEqual(second.scrolls, [(1, 'units')])

    def test_nested_editors_keep_native_delivery_and_do_not_move_the_form(self):
        for kind in ('Text', 'Listbox', 'TCombobox'):
            panel, _, canvas, label, _, _ = self.fixture(); native = Widget(panel, canvas, kind); panel.pointed = native
            self.assertIsNone(panel.wheel(native, -120))
            self.assertEqual(canvas.scrolls, [])
            self.assertEqual(panel.wheel(label, -120), 'break')
            self.assertEqual(native.generated[0][0], '<MouseWheel>')
            self.assertEqual(canvas.scrolls, [])

    def test_pointer_outside_selected_panel_does_not_steal_another_window_wheel(self):
        panel, _, canvas, label, _, _ = self.fixture(); panel.pointed = Widget()
        self.assertIsNone(panel.wheel(label, -120)); self.assertEqual(canvas.scrolls, [])

    def test_scoped_tag_precedes_class_and_covers_later_mapped_controls(self):
        panel, _, canvas, label, _, router = self.fixture()
        self.assertEqual(label.bindtags()[1], router.tag)
        later = Widget(panel, canvas, 'Text')
        panel.bindings['<Map>'](SimpleNamespace(widget=later))
        self.assertEqual(later.bindtags()[1], router.tag)
        panel.bindings['<Destroy>'](SimpleNamespace(widget=panel))
        self.assertFalse(panel.handlers)


class QueueFeedbackContracts(unittest.TestCase):
    def test_button_command_full_or_closed_queue_has_visible_refusal_and_preserves_prior_work(self):
        for closed in (False, True):
            executor = ControllerQueue.__new__(ControllerQueue)
            executor.closed, executor.requests = closed, queue.Queue(maxsize=8)
            for _ in range(8): executor.requests.put_nowait(('snapshot', None))
            notices, labels = [], {}
            app = Companion.__new__(Companion)
            app.queue = executor; app.presence = SimpleNamespace(activity=lambda: None)
            app.status = SimpleNamespace(configure=lambda **options: labels.update(options))
            app._notify = lambda message, key: notices.append(message)
            self.assertFalse(app._command('reconnect'))
            self.assertEqual(executor.requests.qsize(), 8)
            self.assertEqual(labels['text'], 'Action not queued')
            self.assertIn('not started', notices[0])


if __name__ == '__main__': unittest.main()
