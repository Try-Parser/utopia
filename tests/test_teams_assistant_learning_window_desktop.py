"""Learning window: notes saved from Claude Desktop show where they came from and wait for Use or Don't use."""
from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_learning as window, lessons
from teams_assistant.state import Store
from test_teams_assistant_learning_window import Companion, lesson

NOTE = 'I lead the billing team and own the invoice service.'


def note(**values):
    row = {'text': NOTE, 'kind': 'method', 'source': 'owner_taught', 'state': 'retired', 'everyone': True,
           'via': 'claude_desktop', 'pending': True}
    row.update(values)
    return lesson(**row)


class PendingRowTests(unittest.TestCase):
    def show(self, *rows):
        companion = Companion()
        with patch.object(window, 'local_date', return_value='12 Dec 2026'):
            window._fill(companion, list(rows), [])
            companion.choose(0)
        return companion

    def test_a_waiting_note_says_where_it_came_from_and_offers_use_or_dont_use(self):
        companion = self.show(note())
        values = companion.lesson_tree.items[companion.lesson_tree.get_children()[0]]['values']
        self.assertEqual(values[2], 'From Claude Desktop · waiting')
        edit, use, decline = companion.lesson_buttons
        self.assertEqual((use.text, decline.text), ('Use', "Don't use"))
        self.assertNotIn('disabled', use.states)
        self.assertNotIn('disabled', decline.states)
        self.assertEqual(companion.lesson_detail.text, 'Lesson (Note): ' + NOTE + '\nSaved from Claude Desktop on '
                         '12 Dec 2026. Not used in replies until you choose Use.')
        self.assertNotIn('claude_desktop', companion.lesson_detail.text + str(values))   # No internal values shown.

    def test_use_and_dont_use_send_restore_and_retire(self):
        companion = self.show(note())
        window._retire_or_restore(companion)
        window._share_or_decline(companion)
        self.assertEqual(companion.sent, [('lesson_action', {'action': 'restore', 'id': 1}),
                                          ('lesson_action', {'action': 'retire', 'id': 1})])
        self.assertEqual(companion.lesson_status.text, 'Saving…')

    def test_decided_rows_say_what_the_owner_chose(self):
        companion = self.show(note(via='claude_desktop_refused', pending=False))
        values = companion.lesson_tree.items[companion.lesson_tree.get_children()[0]]['values']
        self.assertEqual(values[2], 'From Claude Desktop · not used')
        self.assertIn("You chose Don't use", companion.lesson_detail.text)
        self.assertEqual(companion.lesson_buttons[1].text, 'Use')   # Never used yet: not 'Use again'.
        self.assertEqual(companion.lesson_buttons[2].text, 'Use for everyone')
        self.assertIn('disabled', companion.lesson_buttons[2].states)
        companion = self.show(note(state='active', pending=False, approved=True))
        values = companion.lesson_tree.items[companion.lesson_tree.get_children()[0]]['values']
        self.assertEqual(values[2], 'From Claude Desktop')
        self.assertTrue(companion.lesson_detail.text.endswith('12 Dec 2026. Used in replies.'))

    def test_the_status_line_clears_when_another_row_is_chosen(self):
        companion = self.show(note(), lesson(id=2))
        companion.lesson_status.configure(text='Now used in replies.')
        companion.lesson_shown = 1
        companion.choose(1)
        self.assertEqual(companion.lesson_status.text, '')
        self.assertEqual(companion.lesson_buttons[2].text, 'Use for everyone')


class StoreRoundTripTests(unittest.TestCase):
    def test_use_and_dont_use_report_their_results_through_the_controller(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(Path(temp.name) / 'delivery.sqlite3', clock=lambda: 1000.0)
        self.addCleanup(store.close)
        lessons.ensure_schema(store.db)
        with store.db:
            first = lessons.add(store.db, NOTE, 'method', 'owner_taught', now=1000.0, pending=True)
            second = lessons.add(store.db, 'I own the payments runbook.', 'method', 'owner_taught', now=1000.0, pending=True)

        class Controller:
            path = Path(temp.name) / 'config.json'
            clock = staticmethod(lambda: 1000.0)

            def _config(self):
                return {}

            def review_learning(self):
                return []
        with patch('teams_assistant.profiles.state_directory', return_value=Path(temp.name)):
            review = window.learning_command(Controller(), 'lesson_action', {'action': 'restore', 'id': first})
            self.assertEqual(review['done'], 'Now used in replies.')
            review = window.learning_command(Controller(), 'lesson_action', {'action': 'retire', 'id': second})
            self.assertEqual(review['done'], 'Not used. Choose Use if you change your mind; it stays listed so the '
                                             'same note is not saved again.')
        rows = {row['id']: row for row in review['lessons']}
        self.assertEqual((rows[first]['state'], rows[first]['pending']), ('active', False))
        self.assertEqual((rows[second]['via'], rows[second]['pending']), ('claude_desktop_refused', False))


class RealTkPendingTests(unittest.TestCase):
    """Real Tk proof of Use / Don't use (skipped in the headless tooling container)."""
    def test_use_and_dont_use_buttons_on_a_real_window(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            root = tk.Tk()
        except Exception:   # ImportError without Tk libraries, TclError without a display.
            raise unittest.SkipTest('Tk with a display is required for the real Learning window proof.') from None
        root.withdraw()
        self.addCleanup(root.destroy)
        companion = SimpleNamespace(tk=tk, ttk=ttk, root=root, panel=None, sent=[])
        companion._command = lambda command, payload=None: companion.sent.append((command, payload)) or True
        window.show_learning_review(companion, {'notes': [], 'lessons': [note(), lesson(id=2)]})
        tree = companion.lesson_tree
        tree.selection_set(tree.get_children()[0])
        for _ in range(5):
            root.update()
        edit, use, decline = companion.lesson_buttons
        self.assertEqual((str(use.cget('text')), str(decline.cget('text'))), ('Use', "Don't use"))
        use.invoke()
        decline.invoke()
        self.assertEqual(companion.sent, [('lesson_action', {'action': 'restore', 'id': 1}),
                                          ('lesson_action', {'action': 'retire', 'id': 1})])
        tree.selection_set(tree.get_children()[1])
        for _ in range(5):
            root.update()
        self.assertEqual((str(use.cget('text')), str(decline.cget('text'))), ('Retire', 'Use for everyone'))
        self.assertEqual(str(companion.lesson_status.cget('text')), '')


if __name__ == '__main__':
    unittest.main()
