"""Owner-only learning review: earlier statements and reply lessons, edited on the one controller queue."""
from contextlib import closing
import os
import sqlite3

from . import lessons
from .desktop_diagnostics import safe_text

LEARNING_COMMANDS = frozenset(('review_learning', 'forget_learning', 'lesson_action'))
SOURCE_LABELS = {'owner_taught': 'You taught', 'owner_reply': 'Your reply', 'outcome': 'Coworker reaction'}
EMPTY = 'No lessons yet. Teach one below; others appear after your own replies and reactions to sent replies.'


def _database(controller, mode):
    from .profiles import state_directory
    path = state_directory(controller.path, controller._config()) / 'delivery.sqlite3'
    if not path.is_file():
        return None
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=' + mode, uri=True, timeout=.5 if mode == 'ro' else 2)
    db.row_factory = sqlite3.Row
    return db


def review_notes(controller):
    """Read private recall candidates on the existing controller queue."""
    from .state import Store
    db = _database(controller, 'ro')
    if db is None:
        return []
    with closing(db):
        db.execute('PRAGMA query_only=ON')
        store = Store.__new__(Store)
        store.db, store.clock = db, controller.clock
        return store.learning_review()


def forget_notes(controller):
    """Only change the private recall cutoff; preserve live delivery state."""
    from .state import Store
    db = _database(controller, 'rw')
    if db is None:
        return
    with closing(db):
        store = Store.__new__(Store)
        store.db, store.clock = db, controller.clock
        store.forget_learning()


def review_lessons(controller):
    from .state import Store
    db = _database(controller, 'ro')
    if db is None:
        return []
    with closing(db):
        db.execute('PRAGMA query_only=ON')
        store = Store.__new__(Store)
        store.db, store.clock = db, controller.clock
        return lessons.review(db, controller.clock(), store._learning_cutoff())


def apply_lesson_action(controller, payload):
    db = _database(controller, 'rw')
    if db is None:
        raise ValueError('Start replies once so the learning store exists, then try again.')
    with closing(db):
        lessons.owner_action(db, payload, controller.clock())


def learning_command(controller, command, payload=None):
    """One queue step: apply the owner's change, then return the refreshed review."""
    if command == 'forget_learning':
        controller.forget_learning()
    elif command == 'lesson_action':
        apply_lesson_action(controller, payload)
    return {'notes': controller.review_learning(), 'lessons': review_lessons(controller)}


def show_learning_review(companion, value):
    """Lessons list with Teach / Edit / Retire / Use for everyone; never sends or promotes by itself."""
    tk, ttk = companion.tk, companion.ttk
    from tkinter.scrolledtext import ScrolledText
    notes, rows = (value.get('notes', []), value.get('lessons', [])) if isinstance(value, dict) else (value or [], [])
    window = getattr(companion, 'learning_window', None)
    if window is None or not window.winfo_exists():
        window = tk.Toplevel(companion.panel or companion.root)
        companion.learning_window, companion.lesson_edit_id = window, None
        window.title('Learning')
        window.geometry('880x680')
        ttk.Label(window, wraplength=840, padding=(12, 12, 12, 4), text=(
            'Lessons shape how replies are written. Your teaching and your own replies apply to everyone. '
            'A coworker\'s reactions apply only to that person and chat until you choose Use for everyone. '
            'Lessons never change permissions, tools, recipients or privacy.')).pack(fill='x')
        frame = ttk.LabelFrame(window, text='Reply lessons', padding=8)
        frame.pack(fill='both', expand=True, padx=12, pady=6)
        tree = ttk.Treeview(frame, columns=('lesson', 'source', 'applies', 'learned'), show='headings', height=8,
                            selectmode='browse')
        for column, label, width in (('lesson', 'Lesson', 340), ('source', 'From', 180),
                                     ('applies', 'Applies to', 220), ('learned', 'Learned', 84)):
            tree.heading(column, text=label)
            tree.column(column, width=width, stretch=column == 'lesson')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        companion.lesson_tree = tree
        companion.lesson_detail = ttk.Label(window, wraplength=840, padding=(12, 0))
        companion.lesson_detail.pack(fill='x')
        actions = ttk.Frame(window, padding=(12, 6))
        actions.pack(fill='x')
        companion.lesson_buttons = [
            ttk.Button(actions, text='Edit', command=lambda: _edit(companion)),
            ttk.Button(actions, text='Retire', command=lambda: _act(companion, 'retire')),
            ttk.Button(actions, text='Use for everyone', command=lambda: _share(companion))]
        for button in companion.lesson_buttons:
            button.pack(side='left', padx=(0, 6))
        teach = ttk.LabelFrame(window, text='Teach a lesson', padding=8)
        teach.pack(fill='x', padx=12, pady=6)
        companion.lesson_label = ttk.Label(teach, text='One sentence about how to reply (style or method)')
        companion.lesson_label.pack(anchor='w')
        companion.lesson_text_var = tk.StringVar(window)
        entry_row = ttk.Frame(teach)
        entry_row.pack(fill='x', pady=(4, 0))
        ttk.Entry(entry_row, textvariable=companion.lesson_text_var).pack(side='left', fill='x', expand=True)
        companion.lesson_kind_var = tk.StringVar(window, 'method')
        ttk.Combobox(entry_row, textvariable=companion.lesson_kind_var, values=lessons.KINDS, state='readonly',
                     width=8).pack(side='left', padx=6)
        companion.lesson_save = ttk.Button(entry_row, text='Teach', command=lambda: _save(companion))
        companion.lesson_save.pack(side='left')
        companion.lesson_status = ttk.Label(window, padding=(12, 0))
        companion.lesson_status.pack(fill='x')
        notes_frame = ttk.LabelFrame(window, text='Earlier statements (same person and chat only)', padding=8)
        notes_frame.pack(fill='both', expand=True, padx=12, pady=6)
        companion.learning_text = ScrolledText(notes_frame, wrap='word', font=('Segoe UI', 10), height=6, padx=8, pady=6)
        companion.learning_text.pack(fill='both', expand=True)
        ttk.Button(window, text='Forget all learning',
                   command=lambda: confirm_forget(companion)).pack(anchor='e', padx=12, pady=10)
        tree.bind('<<TreeviewSelect>>', lambda event: _selected(companion))
        if os.name == 'nt':
            from .desktop import ICON
            if ICON.exists():
                try:
                    window.iconbitmap(str(ICON))
                except tk.TclError:
                    pass
    _fill(companion, rows, notes)
    window.deiconify()
    window.lift()


def _fill(companion, rows, notes):
    tree = companion.lesson_tree
    tree.delete(*tree.get_children())
    companion.lesson_rows = {}
    for row in rows:
        applies = 'Everyone' if row['everyone'] else (row['sender_name'] or 'Coworker') + ' · chat ' + row['scope']
        label = SOURCE_LABELS.get(row['source'], '') + (' · retired' if row['state'] == 'retired' else '')
        item = tree.insert('', 'end', values=(safe_text(row['text'], 400), label, applies, row['created'][:10]))
        companion.lesson_rows[item] = row
    _selected(companion)
    if not rows:
        companion.lesson_detail.configure(text=EMPTY)   # Empty state says what happens next, not a blank list.
    text = companion.learning_text
    text.configure(state='normal')
    text.delete('1.0', 'end')
    if not notes:
        text.insert('end', 'No earlier conversation context is available.\n')
    for row in notes:
        from .desktop import display_sender
        text.insert('end', f"{display_sender(row.get('sender_name')) or 'Coworker'} · chat {row['scope']} · {row['created']}\n")
        text.insert('end', safe_text(row['content'], 600) + '\n\n')
    text.configure(state='disabled')


def _current(companion):
    selection = companion.lesson_tree.selection()
    return companion.lesson_rows.get(selection[0]) if selection else None


def _selected(companion):
    row = _current(companion)
    edit, retire, share = companion.lesson_buttons
    for button, enabled in ((edit, row is not None), (retire, row is not None and row['state'] == 'active'),
                            (share, row is not None and not row['everyone'] and row['state'] == 'active')):
        button.state(['!disabled'] if enabled else ['disabled'])
    companion.lesson_detail.configure(text=('Evidence: ' + safe_text(row['evidence'], 240)) if row and row['evidence']
                                      else 'Evidence text is cleared with chat history; the lesson stays.' if row else '')


def _act(companion, action, **values):
    row = _current(companion)
    if row is not None and companion._command('lesson_action', {'action': action, 'id': row['id'], **values}):
        companion.lesson_status.configure(text='Saved.' if action != 'retire' else 'Retired. Edit it to use it again.')


def _share(companion):
    from tkinter import messagebox
    if messagebox.askyesno('Use for everyone', 'Apply this lesson to replies for every coworker and chat?',
                           parent=companion.learning_window):
        _act(companion, 'share')


def _edit(companion):
    row = _current(companion)
    if row is not None:
        companion.lesson_edit_id = row['id']
        companion.lesson_text_var.set(row['text'])
        companion.lesson_kind_var.set(row['kind'])
        companion.lesson_save.configure(text='Save edit')


def _save(companion):
    text = companion.lesson_text_var.get().strip()
    if not text:
        companion.lesson_status.configure(text='Write one sentence about how to reply first.')
        return
    edit_id, companion.lesson_edit_id = companion.lesson_edit_id, None
    payload = ({'action': 'edit', 'id': edit_id, 'text': text} if edit_id is not None
               else {'action': 'teach', 'text': text, 'kind': companion.lesson_kind_var.get()})
    if companion._command('lesson_action', payload):
        companion.lesson_text_var.set('')
        companion.lesson_save.configure(text='Teach')
        companion.lesson_status.configure(text='Saved. It applies to the next replies.')


def confirm_forget(companion):
    from tkinter import messagebox
    window = getattr(companion, 'learning_window', None)
    parent = window if window is not None and window.winfo_exists() else companion.panel or companion.root
    if messagebox.askyesno('Forget all learning', 'Delete every lesson and stop recalling earlier statements? '
                           'Chat history stays.', parent=parent):
        companion._command('forget_learning')
