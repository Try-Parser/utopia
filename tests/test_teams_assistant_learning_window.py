"""Learning window: plain names and dates, edit modal, Type labels, keyboard, retired rows, empty states."""
from datetime import datetime
from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_learning as window
from teams_assistant.state import Store

GOOD = 'Use short bullet points when listing the next steps.'
SCOPE = '3fa2c1d09b7e'


def lesson(**values):
    row = {'id': 1, 'text': GOOD, 'kind': 'style', 'source': 'outcome', 'state': 'active', 'everyone': False,
           'scope': SCOPE, 'scope_name': 'Maria Cruz', 'sender_name': 'Maria Cruz', 'evidence': 'thanks, the bullets helped',
           'approved': False, 'created_epoch': 1765440000.0, 'created': '2025-12-11T08:00:00+00:00'}
    row.update(values)
    return row


class Widget:
    def __init__(self, text=''):
        self.text, self.states = text, set()

    def configure(self, **values):
        self.text = values.get('text', self.text)

    def state(self, flags):
        for flag in flags:
            self.states.discard(flag[1:]) if flag.startswith('!') else self.states.add(flag)


class Tree:
    def __init__(self):
        self.items, self.chosen = {}, ()

    def delete(self, *items):
        for item in items:
            self.items.pop(item)

    def get_children(self):
        return tuple(self.items)

    def insert(self, parent, index, tags=(), values=()):
        item = 'I%d' % (len(self.items) + 1)
        self.items[item] = {'tags': tuple(tags), 'values': tuple(values)}
        return item

    def selection(self):
        return self.chosen

    def selection_set(self, item):
        self.chosen = (item,)

    def see(self, item):
        pass


class Var:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Text:
    def __init__(self):
        self.body = ''

    def configure(self, **values):
        pass

    def delete(self, *where):
        self.body = ''

    def insert(self, where, text):
        self.body += text


class Entry:
    focused = False

    def focus_set(self):
        self.focused = True

    focus_force = focus_set


class Window:
    shown = 0

    def winfo_exists(self):
        return True

    def deiconify(self):
        self.shown += 1

    def lift(self):
        pass


class Companion:
    def __init__(self, queued=True):
        self.sent, self.queued = [], queued
        self.learning_window, self.lesson_tree, self.lesson_rows = Window(), Tree(), {}
        self.lesson_buttons = [Widget('Edit'), Widget('Retire'), Widget('Use for everyone')]
        self.lesson_detail, self.lesson_status, self.learning_text = Widget(), Widget(), Text()
        self.lesson_entry, self.lesson_text_var = Entry(), Var()
        self.lesson_kind_var = Var(window.KIND_LABELS['method'])

    def _command(self, command, payload=None):
        self.sent.append((command, payload))
        return self.queued

    def choose(self, index):
        self.lesson_tree.chosen = (self.lesson_tree.get_children()[index],)
        window._chosen(self)


class PlainLanguageTests(unittest.TestCase):
    def test_dates_are_the_owners_local_date_not_iso_or_utc(self):
        stamp = 1765440000.0
        expected = datetime.fromtimestamp(stamp).strftime('%d %b %Y').lstrip('0')
        self.assertEqual(window.local_date(stamp), expected)
        self.assertEqual(window.local_date('2025-12-11T08:00:00+00:00'), expected)
        for text in (window.local_date(stamp), window.local_date('2025-12-11T08:00:00+00:00')):
            self.assertNotIn('T', text.replace('Dec', ''))
            self.assertNotIn('+', text)
        self.assertEqual(window.local_date('not a time'), '')
        self.assertEqual(window.local_date(True), '')

    def test_chats_are_named_by_the_person_never_by_an_internal_id(self):
        self.assertEqual(window.applies_to(lesson()), 'Only Maria Cruz, in that chat')
        self.assertEqual(window.applies_to(lesson(everyone=True)), 'Everyone')
        hidden = window.applies_to(lesson(scope_name='0b6f2a4e-1d3c-4f5a-9e8b-7c6d5e4f3a2b', sender_name=None))
        self.assertEqual(hidden, 'Only that coworker, in that chat')
        self.assertNotIn(SCOPE, hidden + window.applies_to(lesson()))

    def test_detail_says_why_it_learned_with_the_full_lesson(self):
        long = 'When a coworker asks for a status, ' + 'give the ticket state and the next step clearly ' * 5
        detail = window.lesson_detail(lesson(text=long.strip()))
        self.assertIn(long.strip(), detail)
        self.assertIn('Why it learned this: Maria Cruz said "thanks, the bullets helped"', detail)
        self.assertIn('Lesson (Wording): ', detail)
        self.assertNotIn('((', detail + window.lesson_detail(lesson(kind='method')))
        self.assertEqual(sorted(window.KIND_LABELS.values()), ['Steps to follow', 'Wording'])
        self.assertEqual(window.why_learned(lesson(source='owner_taught', evidence=None)), 'Why it learned this: you taught it.')
        self.assertTrue(window.why_learned(lesson(source='owner_reply', evidence='done')).startswith(
            'Why it learned this: you said "done"'))
        self.assertIn('cleared with chat history', window.why_learned(lesson(evidence='')))
        self.assertEqual(window.why_learned(lesson(owner_text=True, evidence='use Tagalog with him')),
                         'Why it learned this: you said "use Tagalog with him"')   # An owner alias's own words.
        self.assertIn('Retired: not used in replies until you choose Use again.', window.lesson_detail(lesson(state='retired')))


class WindowBehaviourTests(unittest.TestCase):
    def test_empty_list_shows_its_message_inside_the_list_and_focuses_the_entry(self):
        companion = Companion()
        order = []
        companion.lesson_entry.focus_force = lambda: order.append(companion.learning_window.shown)
        window.show_learning_review(companion, {'notes': [], 'lessons': []})
        self.assertEqual(order, [1])   # Focus moves only after the window is shown.
        companion.lesson_entry.focused = True
        (item,) = companion.lesson_tree.items.values()
        self.assertEqual(companion.lesson_detail.text, window.EMPTY_DETAIL)
        self.assertTrue(window.EMPTY_DETAIL.startswith('More lessons appear'))
        self.assertEqual(item['values'][0], window.EMPTY)
        self.assertEqual(item['tags'], ('empty',))
        self.assertTrue(companion.lesson_entry.focused)
        self.assertTrue(all('disabled' in button.states for button in companion.lesson_buttons))
        self.assertEqual(companion.learning_text.body, 'Nothing remembered yet.\n')
        companion.lesson_tree.chosen = companion.lesson_tree.get_children()
        self.assertIsNone(window._current(companion))   # The message row is never a lesson.

    def test_rows_show_type_names_dates_and_retired_rows_offer_use_again(self):
        companion = Companion()
        rows = [lesson(), lesson(id=2, state='retired', kind='method', text='Greet before answering.')]
        notes = [{'sender_name': 'Maria Cruz', 'scope': SCOPE, 'created': '2025-12-11T08:00:00+00:00',
                  'content': 'WEB billing means recurring subscriptions.'}]
        window._fill(companion, rows, notes)
        active, retired = companion.lesson_tree.items.values()
        self.assertEqual(active['values'][1:], ('Wording', 'Coworker reaction', 'Only Maria Cruz, in that chat',
                                                window.local_date(rows[0]['created_epoch'])))
        self.assertEqual(retired['tags'], ('retired',))
        self.assertEqual(retired['values'][1:3], ('Steps to follow', 'Coworker reaction · retired'))
        self.assertNotIn(SCOPE, companion.learning_text.body)
        self.assertIn('Maria Cruz · ' + window.local_date('2025-12-11T08:00:00+00:00'), companion.learning_text.body)
        companion.choose(1)
        edit, retire, share = companion.lesson_buttons
        self.assertEqual(retire.text, 'Use again')
        self.assertEqual(('disabled' in edit.states, 'disabled' in retire.states, 'disabled' in share.states),
                         (False, False, True))
        window._retire_or_restore(companion)
        self.assertEqual(companion.sent[-1], ('lesson_action', {'action': 'restore', 'id': 2}))
        companion.choose(0)
        self.assertEqual(retire.text, 'Retire')
        window._retire_or_restore(companion)
        self.assertEqual(companion.sent[-1], ('lesson_action', {'action': 'retire', 'id': 1}))

    def test_teach_sends_the_plain_type_and_status_follows_the_real_result(self):
        companion = Companion()
        window._fill(companion, [], [])
        companion.lesson_text_var.set(GOOD)
        companion.lesson_kind_var.set('Wording')
        self.assertEqual(window._save(companion), 'break')   # Enter teaches and stops there.
        self.assertEqual(companion.sent[-1], ('lesson_action', {'action': 'teach', 'text': GOOD, 'kind': 'style'}))
        self.assertEqual(companion.lesson_status.text, 'Saving…')
        window.learning_error(companion, 'That lesson cannot be saved.')
        self.assertEqual(companion.lesson_status.text, 'That lesson cannot be saved.')
        window.learning_error(companion, 'Some other step failed.')
        self.assertEqual(companion.lesson_status.text, 'That lesson cannot be saved.')   # Only its own action.
        window.show_learning_review(companion, {'notes': [], 'lessons': [lesson()], 'done': 'Now used for everyone.'})
        self.assertEqual(companion.lesson_status.text, 'Now used for everyone.')
        busy = Companion(queued=False)
        busy.lesson_text_var.set(GOOD)
        window._save(busy)
        self.assertEqual(busy.lesson_text_var.get(), GOOD)
        self.assertIn('Try again', busy.lesson_status.text)

    def test_result_stays_beside_the_changed_row_and_clears_on_another_choice(self):
        companion = Companion()
        rows = [lesson(), lesson(id=2, text='Greet before answering.')]
        window._fill(companion, rows, [])
        companion.choose(1)
        window._submit(companion, {'action': 'share', 'id': 2})
        shared = [rows[0], lesson(id=2, text='Greet before answering.', everyone=True)]
        window.show_learning_review(companion, {'notes': [], 'lessons': shared[::-1], 'done': 'Now used for everyone.'})
        self.assertEqual(window._current(companion)['id'], 2)   # Re-selected although it moved in the list.
        window._chosen(companion)   # The refresh's own selection event keeps the result.
        self.assertEqual(companion.lesson_status.text, 'Now used for everyone.')
        self.assertEqual(window.applies_to(window._current(companion)), 'Everyone')
        companion.choose(1)
        self.assertEqual(companion.lesson_status.text, '')   # Another row: the result no longer describes it.

    def test_use_for_everyone_asks_first(self):
        companion = Companion()
        window._fill(companion, [lesson()], [])
        companion.choose(0)
        for answer in (False, True):
            ask = SimpleNamespace(askyesno=lambda *args, **values: answer)
            with patch.dict(sys.modules, {'tkinter': SimpleNamespace(messagebox=ask), 'tkinter.messagebox': ask}):
                window._share(companion)
            self.assertEqual(len(companion.sent), int(answer))
        self.assertEqual(companion.sent, [('lesson_action', {'action': 'share', 'id': 1})])


class DoneMessageTests(unittest.TestCase):
    def test_each_lesson_action_reports_what_happened(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        now = [1000.0]
        store = Store(Path(temp.name) / 'delivery.sqlite3', clock=lambda: now[0])
        self.addCleanup(store.close)

        class Controller:
            path = Path(temp.name) / 'config.json'
            clock = staticmethod(lambda: now[0])

            def _config(self):
                return {}

            def review_learning(self):
                return []
        with patch('teams_assistant.profiles.state_directory', return_value=Path(temp.name)):
            review = window.learning_command(Controller(), 'lesson_action', {'action': 'teach', 'text': GOOD, 'kind': 'style'})
            self.assertEqual(review['done'], 'Saved. It applies to the next replies.')
            lesson_id = review['lessons'][0]['id']
            for action, message in (('retire', 'Retired. Choose Use again to bring it back.'), ('restore', 'Back in use.'),
                                    ('share', 'Now used for everyone.')):
                review = window.learning_command(Controller(), 'lesson_action', {'action': action, 'id': lesson_id})
                self.assertEqual(review['done'], message)
            self.assertIsNone(window.learning_command(Controller(), 'review_learning')['done'])


class RealTkLearningWindowTests(unittest.TestCase):
    """Real keyboard proof; needs Tk and a display (skipped in the headless tooling container)."""
    def setUp(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            self.root = tk.Tk()
        except Exception:   # ImportError without Tk libraries, TclError without a display.
            raise unittest.SkipTest('Tk with a display is required for the real Learning window proof.') from None
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.companion = SimpleNamespace(tk=tk, ttk=ttk, root=self.root, panel=None, sent=[])
        self.companion._command = lambda command, payload=None: self.companion.sent.append((command, payload)) or True

    def key(self, widget, sequence):
        widget.focus_force()
        self.pump()
        widget.event_generate(sequence)

    def pump(self):
        for _ in range(5):
            self.root.update()

    def test_enter_teaches_escape_closes_and_the_edit_modal_saves_or_cancels(self):
        companion = self.companion
        window.show_learning_review(companion, {'notes': [], 'lessons': []})
        self.pump()
        self.assertEqual(companion.learning_window.focus_get(), companion.lesson_entry)   # Empty list: ready to teach.
        self.assertEqual(str(companion.lesson_save.cget('default')), 'active')
        companion.lesson_text_var.set(GOOD)
        self.key(companion.lesson_entry, '<Return>')
        self.pump()
        self.assertEqual(companion.sent[-1], ('lesson_action', {'action': 'teach', 'text': GOOD, 'kind': 'method'}))
        window.show_learning_review(companion, {'notes': [], 'lessons': [lesson(), lesson(id=2, state='retired')]})
        self.assertEqual(str(companion.lesson_tree.tag_configure('retired', 'foreground')), window.RETIRED_GREY)
        companion.lesson_tree.selection_set(companion.lesson_tree.get_children()[0])
        self.pump()
        dialog = window.open_edit(companion)
        self.pump()
        self.key(dialog.focus_get() or dialog, '<Escape>')
        self.pump()
        self.assertFalse(dialog.winfo_exists())
        dialog = window.open_edit(companion)
        self.pump()
        self.key(dialog.focus_get() or dialog, '<Return>')
        self.pump()
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(companion.sent[-1], ('lesson_action', {'action': 'edit', 'id': 1, 'text': GOOD}))
        tree = companion.lesson_tree
        tree.selection_set(tree.get_children()[1])
        self.pump()
        window._submit(companion, {'action': 'share', 'id': 2})
        window.show_learning_review(companion, {'notes': [], 'done': 'Now used for everyone.',
                                                'lessons': [lesson(id=2, everyone=True), lesson()]})
        self.pump()   # The refresh's own selection event keeps the result beside the changed row.
        self.assertEqual((window._current(companion)['id'], str(companion.lesson_status.cget('text'))),
                         (2, 'Now used for everyone.'))
        tree.selection_set(tree.get_children()[1])
        self.pump()
        self.assertEqual(str(companion.lesson_status.cget('text')), '')
        self.key(companion.lesson_entry, '<Escape>')
        self.pump()
        self.assertEqual(companion.learning_window.state(), 'withdrawn')


if __name__ == '__main__':
    unittest.main()
