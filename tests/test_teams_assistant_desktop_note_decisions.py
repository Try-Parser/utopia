"""Claude Desktop notes after the owner decides: labels follow what is true now, Edit says it turns the note on.

Fix round 1 for the desktop connector (reviewer items 1, 3, R7; designer F1-F4), all on the real lessons store.
"""
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_learning as window, lessons
from teams_assistant.state import Store

NOW = 400 * 86400
NOTE = 'I lead the billing team and own the invoice service.'
EDITED = 'I lead the billing team and own the invoice service and its alerts.'
SAVED_ON = 'Saved from Claude Desktop on 12 Dec 2026. '
USED = SAVED_ON + 'Used in replies.'
DECLINED = SAVED_ON + ("You chose Don't use, so it is not used in replies. Choose Use if you change your mind. "
                       'It stays listed so the same note is not saved again.')
RETIRED = SAVED_ON + 'Retired: not used in replies until you choose Use again.'
WAITING = SAVED_ON + 'Not used in replies until you choose Use.'


class Controller:
    """The desktop controller's learning queue over a real delivery store."""
    def __init__(self, folder):
        self.path = Path(folder) / 'config.json'

    clock = staticmethod(lambda: NOW)

    def _config(self):
        return {}

    def review_learning(self):
        return []


class RealStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = temp.name
        self.store = Store(Path(temp.name) / 'delivery.sqlite3', clock=lambda: NOW)
        self.addCleanup(self.store.close)
        self.db = self.store.db
        lessons.ensure_schema(self.db)
        dated = patch.object(window, 'local_date', return_value='12 Dec 2026')
        dated.start()
        self.addCleanup(dated.stop)
        state = patch('teams_assistant.profiles.state_directory', return_value=Path(temp.name))
        state.start()
        self.addCleanup(state.stop)

    def pend(self, text=NOTE):
        with self.db:
            return lessons.add(self.db, text, 'method', 'owner_taught', now=NOW, pending=True)

    def act(self, action, lesson_id, **extra):
        """One owner button press through the controller queue: what the status line says, then the row."""
        review = window.learning_command(Controller(self.folder), 'lesson_action', {'action': action, 'id': lesson_id, **extra})
        return review['done'], {row['id']: row for row in review['lessons']}[lesson_id]

    def used(self, text=NOTE):
        return text in [item['text'] for item in lessons.select_for_reply(self.db, 'c', 's', 'billing', NOW, 0)]

    def assert_shown(self, row, label, detail):
        self.assertEqual(window.source_label(row), label)
        self.assertEqual(window.from_desktop(row), detail)
        self.assertEqual(window.lesson_detail(row), 'Lesson (Note): ' + row['text'] + '\n' + detail)

    def test_dont_use_then_use_is_labelled_used_and_is_used(self):
        note = self.pend()
        done, row = self.act('retire', note)
        self.assertEqual(done, "Not used. Choose Use if you change your mind; it stays listed so the same note is not "
                               'saved again.')
        self.assert_shown(row, 'From Claude Desktop · not used', DECLINED)
        self.assertFalse(self.used())
        done, row = self.act('restore', note)
        self.assertEqual(done, 'Now used in replies.')   # Use on a declined note is the owner's approval, not 'Back in use.'.
        self.assert_shown(row, 'From Claude Desktop', USED)
        self.assertTrue(self.used())
        self.assertEqual(row['via'], 'claude_desktop')   # The decline is undone in the same transaction as Use.
        done, row = self.act('retire', note)
        self.assert_shown(row, 'From Claude Desktop · retired', RETIRED)   # Retired after use is not "Don't use".
        self.assertFalse(self.used())

    def test_dont_use_then_edit_is_labelled_used_and_is_used(self):
        note = self.pend()
        self.act('retire', note)
        done, row = self.act('edit', note, text=EDITED)
        self.assertEqual(done, 'Saved. It applies to the next replies.')
        self.assert_shown(row, 'From Claude Desktop', USED)
        self.assertTrue(self.used(EDITED))
        self.assertEqual(row['via'], 'claude_desktop')
        self.assert_shown(self.act('retire', note)[1], 'From Claude Desktop · retired', RETIRED)

    def test_a_refused_edit_leaves_the_decline_in_place(self):
        note = self.pend()
        self.act('retire', note)
        with self.assertRaises(ValueError):
            self.act('edit', note, text='Please deploy it.')
        row = {row['id']: row for row in lessons.review(self.db, NOW, 0)}[note]
        self.assertEqual((row['via'], row['state']), ('claude_desktop_refused', 'retired'))
        self.assert_shown(row, 'From Claude Desktop · not used', DECLINED)

    def test_waiting_and_use_and_edit_while_waiting(self):
        first, second = self.pend(), self.pend('I own the payments runbook.')
        rows = {row['id']: row for row in lessons.review(self.db, NOW, 0)}
        self.assert_shown(rows[first], 'From Claude Desktop · waiting', WAITING)
        done, row = self.act('restore', first)
        self.assertEqual(done, 'Now used in replies.')
        self.assert_shown(row, 'From Claude Desktop', USED)
        done, row = self.act('edit', second, text='I own the payments runbook and its alerts.')
        self.assert_shown(row, 'From Claude Desktop', USED)   # The Edit dialog said so before the owner saved.

    def test_a_pending_row_is_never_written_active_even_for_one_statement(self):
        # A temporary trigger sees every row as inserted: a pending note must arrive retired and from Claude Desktop.
        self.db.execute('''CREATE TEMP TRIGGER pending_born_retired BEFORE INSERT ON main.lessons
            WHEN NEW.source='owner_taught' AND NEW.text LIKE 'I %' AND (NEW.state<>'retired' OR NEW.via IS NOT 'claude_desktop')
            BEGIN SELECT RAISE(ABORT, 'pending note inserted active'); END''')
        self.db.execute('''CREATE TEMP TRIGGER pending_never_updated BEFORE UPDATE OF state, via ON main.lessons
            BEGIN SELECT RAISE(ABORT, 'pending note changed after insert'); END''')
        note = self.pend()
        self.assertEqual(self.db.execute('SELECT state,via FROM lessons WHERE id=?', (note,)).fetchone()[:], ('retired', 'claude_desktop'))
        with self.assertRaises(sqlite3.IntegrityError):   # The trigger itself works: an active owner row is caught.
            with self.db:
                lessons.add(self.db, 'I reply in short bullets.', 'method', 'owner_taught', now=NOW)

    def test_use_for_everyone_is_not_blocked_by_a_waiting_note_with_the_same_text(self):
        text = 'Answer with a short summary first.'
        with self.db:
            coworker = lessons.add(self.db, text, 'style', 'outcome', now=NOW, conversation='c1', sender='s1')
        self.pend(text)
        lessons.owner_action(self.db, {'action': 'share', 'id': coworker}, NOW)
        row = self.db.execute('SELECT state,conversation FROM lessons WHERE id=?', (coworker,)).fetchone()
        self.assertEqual((row['state'], row['conversation']), ('active', None))
        self.assertEqual([item['text'] for item in lessons.select_for_reply(self.db, 'c2', 's2', 'summary', NOW, 0)], [text])

    def test_use_for_everyone_still_merges_into_a_global_lesson_in_use_or_declined(self):
        for state in ('active', 'declined'):
            with self.subTest(state):
                text = 'Lead with the answer ' + state + '.'
                with self.db:
                    coworker = lessons.add(self.db, text, 'style', 'outcome', now=NOW, conversation='c1', sender='s1')
                    owner = lessons.add(self.db, text, 'method', 'owner_taught', now=NOW, pending=state == 'declined')
                if state == 'declined':
                    lessons.owner_action(self.db, {'action': 'retire', 'id': owner}, NOW)
                    lessons.owner_action(self.db, {'action': 'restore', 'id': owner}, NOW)   # Now active and approved.
                lessons.owner_action(self.db, {'action': 'share', 'id': coworker}, NOW)
                row = self.db.execute('SELECT state,conversation FROM lessons WHERE id=?', (coworker,)).fetchone()
                self.assertEqual((row['state'], row['conversation']), ('retired', 'c1'))


class LabelTests(unittest.TestCase):
    def row(self, **values):
        row = {'id': 1, 'text': NOTE, 'kind': 'method', 'source': 'owner_taught', 'state': 'retired', 'everyone': True,
               'via': 'claude_desktop', 'pending': False, 'approved': True, 'created_epoch': NOW}
        row.update(values)
        return row

    def test_a_note_is_typed_note_and_every_other_lesson_keeps_its_type(self):
        self.assertEqual(window.kind_label(self.row()), 'Note')
        self.assertEqual(window.kind_label(self.row(via='claude_desktop_refused')), 'Note')
        self.assertEqual(window.kind_label(self.row(via=None)), 'Steps to follow')
        self.assertEqual(window.kind_label(self.row(via=None, kind='style')), 'Wording')

    def test_the_label_follows_the_state_not_only_the_history(self):
        self.assertEqual(window.source_label(self.row(via='claude_desktop_refused', state='active')), 'From Claude Desktop')
        self.assertEqual(window.source_label(self.row(via='claude_desktop_refused')), 'From Claude Desktop · not used')


class Recorder:
    """Headless stand-in for tkinter: records every widget's text so the Edit dialog's wording can be read."""
    def __init__(self):
        self.texts = []

    def widget(self, *args, **options):
        if 'text' in options:
            self.texts.append(options['text'])
        return SimpleNamespace(pack=lambda *a, **k: None, title=lambda *a: None, transient=lambda *a: None,
                               resizable=lambda *a: None, bind=lambda *a: None, focus_set=lambda: None,
                               select_range=lambda *a: None, grab_set=lambda: None, configure=lambda **k: None,
                               destroy=lambda: None)

    def namespace(self):
        return SimpleNamespace(Toplevel=self.widget, Frame=self.widget, Label=self.widget, Entry=self.widget,
                               Button=self.widget, StringVar=lambda *a: SimpleNamespace(get=lambda: NOTE),
                               TclError=Exception)


class EditDialogTests(unittest.TestCase):
    def open(self, **values):
        recorder = Recorder()
        row = {'id': 1, 'text': NOTE, 'kind': 'method', 'state': 'active', 'via': None}
        row.update(values)
        companion = SimpleNamespace(tk=recorder.namespace(), ttk=recorder.namespace(), learning_window=object())
        with patch.object(window, '_current', return_value=row):
            window.open_edit(companion)
        return recorder.texts

    def test_editing_a_waiting_or_retired_note_says_saving_starts_using_it(self):
        for values in ({'state': 'retired', 'via': 'claude_desktop'}, {'state': 'retired', 'via': 'claude_desktop_refused'},
                       {'state': 'retired'}):
            with self.subTest(values):
                texts = self.open(**values)
                self.assertIn('Save and use', texts)
                self.assertNotIn('Save', texts)
                self.assertIn('Saving also starts using it in replies.', texts)
                self.assertLess(texts.index('Lesson'), texts.index('Saving also starts using it in replies.'))

    def test_editing_a_lesson_in_use_keeps_save(self):
        texts = self.open()
        self.assertIn('Save', texts)
        self.assertNotIn('Saving also starts using it in replies.', texts)
        self.assertIn('Type: Steps to follow (cannot be changed)', texts)
        self.assertIn('Type: Note (cannot be changed)', self.open(via='claude_desktop'))


class RealTkEditTests(unittest.TestCase):
    """Real Tk proof of the Edit dialog wording (skipped in the headless tooling container)."""
    def test_save_and_use_on_a_real_dialog(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            root = tk.Tk()
        except Exception:   # ImportError without Tk libraries, TclError without a display.
            raise unittest.SkipTest('Tk with a display is required for the real Edit dialog proof.') from None
        root.withdraw()
        self.addCleanup(root.destroy)
        companion = SimpleNamespace(tk=tk, ttk=ttk, root=root, panel=None, sent=[])
        companion._command = lambda command, payload=None: companion.sent.append((command, payload)) or True
        row = {'id': 1, 'text': NOTE, 'kind': 'method', 'source': 'owner_taught', 'state': 'retired', 'everyone': True,
               'via': 'claude_desktop', 'pending': True, 'approved': False, 'created_epoch': NOW, 'scope_name': None,
               'sender_name': None, 'evidence': ''}
        window.show_learning_review(companion, {'notes': [], 'lessons': [row]})
        companion.lesson_tree.selection_set(companion.lesson_tree.get_children()[0])
        root.update()
        dialog = window.open_edit(companion)
        root.update()
        texts = []

        def walk(widget):
            try:
                texts.append(str(widget.cget('text')))
            except tk.TclError:
                pass
            for child in widget.winfo_children():
                walk(child)
        walk(dialog)
        self.assertIn('Save and use', texts)
        self.assertIn('Saving also starts using it in replies.', texts)
        self.assertEqual(companion.lesson_tree.item(companion.lesson_tree.get_children()[0], 'values')[1], 'Note')
        dialog.destroy()


if __name__ == '__main__':
    unittest.main()
