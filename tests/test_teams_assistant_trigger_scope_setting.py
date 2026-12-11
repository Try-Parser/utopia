"""Reply behavior: the 'Who can start work' control for native_trigger_scope (default anyone, ADR 0042)."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import behavior
from teams_assistant.behavior import reply_behavior
from teams_assistant.desktop import Companion
from teams_assistant.desktop_local_ai import TRIGGER_SCOPE_HELP, TRIGGER_SCOPES, build_local_ai_section


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class TriggerScopeSettingTests(unittest.TestCase):
    def form(self, scope_label):
        defaults = reply_behavior({})
        choices = {'tone': {'Natural': 'natural', 'Professional': 'professional', 'Direct': 'direct'},
                   'length': {'Short': 'short', 'Balanced': 'balanced', 'Detailed': 'detailed'},
                   'clarification': {'Answer the supported part first': 'answer_first',
                                     'Ask when more information is needed': 'ask_when_needed'},
                   'acknowledgement_mode': {'Natural': 'natural', 'Exact text': 'fixed'},
                   'native_trigger_scope': TRIGGER_SCOPES}
        variables = {}
        for key, value in defaults.items():
            if key in ('instructions', 'examples', 'work_folders'):
                continue
            label = next((name for name, code in choices.get(key, {}).items() if code == value), value)
            variables[key] = Value(label)
        variables['native_trigger_scope'].set(scope_label)
        return SimpleNamespace(behavior_vars=variables, behavior_choices=choices, behavior_examples=[],
                               behavior_instructions=SimpleNamespace(get=lambda *args: ''), behavior_work_folders=[])

    def test_labels_cover_exactly_the_saved_values_and_the_default_reads_anyone(self):
        self.assertEqual(tuple(TRIGGER_SCOPES.values()), behavior._CHOICES['native_trigger_scope'])
        self.assertEqual(reply_behavior({})['native_trigger_scope'], 'anyone')
        self.assertEqual(next(label for label, code in TRIGGER_SCOPES.items() if code == 'anyone'),
                         'Anyone in approved chats')

    def test_saving_the_form_writes_the_chosen_scope(self):
        for label, code in TRIGGER_SCOPES.items():
            with self.subTest(label=label):
                self.assertEqual(Companion._collect_behavior(self.form(label))['native_trigger_scope'], code)
        with self.assertRaisesRegex(ValueError, 'listed'):
            Companion._collect_behavior(self.form('Everyone everywhere'))


class RealTkTriggerScopeTests(unittest.TestCase):
    """Real Tk proof; needs Tk and a display (skipped in the headless tooling container)."""
    def setUp(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            self.root = tk.Tk()
        except Exception:   # ImportError without Tk libraries, TclError without a display.
            raise unittest.SkipTest('Tk with a display is required for the real Reply behavior proof.') from None
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.tk, self.ttk = tk, ttk

    def test_the_section_offers_two_plain_choices_with_their_meaning_and_loads_into_the_form(self):
        companion = SimpleNamespace(tk=self.tk, ttk=self.ttk, behavior_choices={},
                                    behavior_vars={key: self.tk.StringVar() for key in ('native_timeout_seconds', 'native_workspace')},
                                    _choose_native_workspace=lambda: None)
        form = self.ttk.Frame(self.root)
        form.pack(fill='both', expand=True)
        section = build_local_ai_section(companion, form)
        combo = companion.trigger_scope_combo
        self.assertEqual(tuple(combo.cget('values')), tuple(TRIGGER_SCOPES))
        self.assertEqual(str(combo.cget('state')), 'readonly')
        self.assertEqual(companion.behavior_choices['native_trigger_scope'], TRIGGER_SCOPES)
        labels = [str(child.cget('text')) for child in section.winfo_children() if child.winfo_class() == 'TLabel']
        self.assertIn('Who can start work', labels)
        self.assertEqual(labels[labels.index('Who can start work') + 1], TRIGGER_SCOPE_HELP)
        combo.current(1)
        self.assertEqual(companion.behavior_vars['native_trigger_scope'].get(), 'Only me')
        self.root.deiconify()   # Keyboard traversal reaches only viewable widgets.
        combo.focus_force()
        self.root.update()
        self.assertEqual(str(combo.tk_focusNext().winfo_class()), 'TSpinbox')


if __name__ == '__main__':
    unittest.main()
