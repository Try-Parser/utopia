"""Real synthetic Tk events; requires an actual development display (e.g. Xvfb)."""
from pathlib import Path
import queue
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import Companion, ControllerQueue
from teams_assistant.desktop_interaction import PanelWheelRouter, history_position, restore_history_position

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:
    tk = ttk = None


class RealPanelEvents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if tk is None: raise unittest.SkipTest('Tk is unavailable; real desktop interaction proof is required separately.')
        try:
            probe = tk.Tk(); probe.destroy()
        except tk.TclError:
            raise unittest.SkipTest('A real display is required for desktop interaction proof.') from None

    def setUp(self):
        self.root = tk.Tk(); self.root.geometry('520x340+10+10')
        self.errors = []
        self.root.report_callback_exception = lambda kind, value, traceback: self.errors.append((kind, str(value)))
        self.tabs = ttk.Notebook(self.root); self.tabs.pack(fill='both', expand=True)
        self.settings, self.behavior, self.history_tab = (ttk.Frame(self.tabs) for _ in range(3))
        for tab, name in ((self.settings, 'Settings'), (self.behavior, 'Reply behavior'), (self.history_tab, 'History')):
            self.tabs.add(tab, text=name)
        self.canvas = tk.Canvas(self.settings, highlightthickness=0); self.canvas.pack(fill='both', expand=True)
        self.form = ttk.Frame(self.canvas); self.canvas.create_window(0, 0, window=self.form, anchor='nw')
        self.label = ttk.Label(self.form, text='Settings form')
        self.label.pack()
        for index in range(80): ttk.Label(self.form, text='Synthetic setting ' + str(index)).pack()
        self.form.bind('<Configure>', lambda event: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.history = tk.Text(self.history_tab, wrap='none'); self.history.pack(fill='both', expand=True)
        self.history.insert('end', '\n'.join('History line ' + str(index) for index in range(120)))
        self.history.configure(state='disabled')
        self.router = PanelWheelRouter(self.root, self.target)
        self.root.update(); self.root.lift(); self.tabs.focus_force()

    def target(self):
        return self.history if self.tabs.select() == str(self.history_tab) else self.canvas if self.tabs.select() == str(self.settings) else None

    def tearDown(self):
        try: self.assertEqual(self.errors, [])
        finally: self.root.destroy()

    def wheel(self, recipient, pointed, delta=-120, sequence='<MouseWheel>'):
        self.root.lift(); self.root.update()
        options = {'rootx': pointed.winfo_rootx()+min(10, pointed.winfo_width()//2),
                   'rooty': pointed.winfo_rooty()+min(10, pointed.winfo_height()//2)}
        actual = self.root.winfo_containing(options['rootx'], options['rooty'])
        while actual is not None and actual is not pointed:
            actual = getattr(actual, 'master', None)
        self.assertIs(actual, pointed, 'Synthetic wheel pointer must reach the intended test widget.')
        if sequence == '<MouseWheel>': options['delta'] = delta
        recipient.event_generate(sequence, **options)
        self.root.update()

    def test_settings_wheel_from_child_controls_and_precision_stream(self):
        initial = self.canvas.yview()[0]
        self.wheel(self.label, self.label, -30)
        self.wheel(self.label, self.label, -30)
        self.wheel(self.label, self.label, -30)
        self.assertEqual(self.canvas.yview()[0], initial)
        self.wheel(self.label, self.label, -30)
        self.assertGreater(self.canvas.yview()[0], initial)
        self.wheel(self.canvas, self.canvas, 120)
        self.assertEqual(self.canvas.yview()[0], 0)

    def test_history_scrolls_with_notebook_focus_without_click_or_drag(self):
        self.tabs.select(self.history_tab); self.root.update(); self.tabs.focus_force()
        self.wheel(self.tabs, self.history)
        self.assertGreater(self.history.yview()[0], 0)
        self.assertEqual(self.tabs.select(), str(self.history_tab))
        self.assertEqual(str(self.history['state']), 'disabled')

    def test_nested_text_and_listbox_scroll_natively_without_moving_the_outer_form(self):
        for kind in ('Text', 'Listbox'):
            with self.subTest(kind=kind):
                self.canvas.yview_moveto(0)
                native = tk.Text(self.form, height=3) if kind == 'Text' else tk.Listbox(self.form, height=3)
                native.pack(before=self.label)
                if kind == 'Text': native.insert('end', '\n'.join(str(index) for index in range(80)))
                else:
                    for index in range(80): native.insert('end', str(index))
                self.root.update()
                initial = self.canvas.yview()[0]
                sequence = '<Button-5>' if self.router.windowing == 'x11' else '<MouseWheel>'
                self.wheel(self.tabs, native, sequence=sequence)
                self.assertGreater(native.yview()[0], 0)
                self.assertEqual(self.canvas.yview()[0], initial)
                native.destroy()

    def test_scope_does_not_scroll_an_inactive_tab_or_foreign_window(self):
        self.tabs.select(self.behavior); self.root.update()
        initial = self.canvas.yview()[0]
        self.wheel(self.tabs, self.tabs)
        self.assertEqual(self.canvas.yview()[0], initial)

    def test_reading_anchor_stays_on_the_same_old_message_after_new_history_arrives(self):
        self.tabs.select(self.history_tab); self.root.update()
        def fill(prefix):
            self.history.configure(state='normal'); self.history.delete('1.0', 'end')
            marks = {}
            for key in prefix + list(range(30)):
                mark = 'history-row-' + str(key); self.history.mark_set(mark, 'end-1c'); self.history.mark_gravity(mark, 'left')
                marks[key] = mark
                self.history.insert('end', ('Message ' + str(key) + '\n') + 'Synthetic details\n'*4)
            self.history.configure(state='disabled'); self.root.update()
            return marks
        marks = fill([]); self.history.yview('history-row-12'); self.root.update()
        old_key = history_position(self.history, marks)['key']
        position = history_position(self.history, marks)
        marks = fill([-3, -2, -1]); restore_history_position(self.history, position, marks); self.root.update()
        self.assertEqual(history_position(self.history, marks)['key'], old_key)

    def test_real_button_invoke_reports_a_rejected_queue_instead_of_silence(self):
        executor = ControllerQueue.__new__(ControllerQueue); executor.closed = False; executor.requests = queue.Queue(maxsize=8)
        for _ in range(8): executor.requests.put_nowait(('snapshot', None))
        app = Companion.__new__(Companion); app.queue = executor; app.presence = SimpleNamespace(activity=lambda: None)
        app.status = ttk.Label(self.root); app.status.pack(); app.settings_message = ttk.Label(self.root); app.settings_message.pack()
        notices = []; app._notify = lambda text, key: notices.append(text)
        button = ttk.Button(self.root, text='Reconnect Microsoft', command=lambda: app._command('reconnect')); button.pack()
        self.root.update(); button.invoke(); self.root.update()
        self.assertEqual(app.status['text'], 'Action not queued')
        self.assertIn('not started', app.settings_message['text'])
        self.assertEqual(len(notices), 1); self.assertEqual(executor.requests.qsize(), 8)


if __name__ == '__main__': unittest.main()
