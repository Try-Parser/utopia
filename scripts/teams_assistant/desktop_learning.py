"""Owner-only learning review: earlier statements and reply lessons, edited on the one controller queue."""
from contextlib import closing
from datetime import datetime
import os
import sqlite3

from . import lessons
from .desktop_diagnostics import safe_text

LEARNING_COMMANDS = frozenset(('review_learning', 'forget_learning', 'lesson_action'))
SOURCE_LABELS = {'owner_taught': 'You taught', 'owner_reply': 'Your reply', 'outcome': 'Coworker reaction'}
EMPTY = 'No lessons yet. Teach one below.'
EMPTY_DETAIL = 'More lessons appear after you answer a coworker yourself and after coworkers react to sent replies.'
KIND_LABELS = {'style': 'Wording', 'method': 'Steps to follow'}
NOTES_TITLE = 'What coworkers told the assistant (used only in that same chat)'
NOTES_EMPTY = 'Nothing remembered yet.'
DONE = {'teach': 'Saved. It applies to the next replies.', 'edit': 'Saved. It applies to the next replies.',
        'retire': 'Retired. Choose Use again to bring it back.', 'restore': 'Back in use.',
        'share': 'Now used for everyone.', 'approved': 'Now used in replies.',
        'declined': "Not used. Choose Use if you change your mind; it stays listed so the same note is not saved again."}
DESKTOP = 'From Claude Desktop'
NOTE_KIND = 'Note'   # Claude Desktop saves facts about the owner's work, not only steps to follow.
RETIRED_GREY = '#6b6b6b'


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
        return lessons.owner_action(db, payload, controller.clock())


def learning_command(controller, command, payload=None):
    """One queue step: apply the owner's change, then return the refreshed review and what was done."""
    done = None
    if command == 'forget_learning':
        controller.forget_learning()
    elif command == 'lesson_action':
        outcome = apply_lesson_action(controller, payload)
        done = DONE.get(outcome or payload.get('action'))
    return {'notes': controller.review_learning(), 'lessons': review_lessons(controller), 'done': done}


def local_date(value):
    """Epoch seconds or an ISO time as the owner's local date ('11 Dec 2026'); '' when unreadable."""
    from .learning import created_epoch
    stamp = value if isinstance(value, (int, float)) and not isinstance(value, bool) else created_epoch(value)
    try:
        return datetime.fromtimestamp(stamp).strftime('%d %b %Y').lstrip('0')
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


def _name(value, fallback):
    from .desktop_diagnostics import display_sender
    return display_sender(value) or fallback


def applies_to(row):
    """Plain scope: a chat is named by the person in it, never by an internal id."""
    if row['everyone']:
        return 'Everyone'
    return 'Only ' + _name(row.get('scope_name') or row.get('sender_name'), 'that coworker') + ', in that chat'


def why_learned(row):
    evidence = safe_text(row.get('evidence') or '', 600)
    if row['source'] == 'owner_taught':
        return 'Why it learned this: you taught it.'
    owner = row['source'] == 'owner_reply' or row.get('owner_text')   # The owner's own words, from any account.
    who = 'you' if owner else _name(row.get('sender_name'), 'a coworker')
    if evidence:
        return 'Why it learned this: ' + who + ' said "' + evidence + '"'
    return 'Why it learned this: ' + who + ' wrote a message that was later cleared with chat history; the lesson stays.'


def kind_label(row):
    return NOTE_KIND if row.get('via') else KIND_LABELS.get(row['kind'], row['kind'])


def _declined(row):
    """Don't use chosen and still retired: what is true now, not only what the owner chose once."""
    return row.get('via') == 'claude_desktop_refused' and row['state'] == 'retired'


def from_desktop(row):
    """Whether a note saved from Claude Desktop is used now; '' for every other lesson."""
    if not row.get('via'):
        return ''
    saved = 'Saved from Claude Desktop on ' + local_date(row.get('created_epoch', row.get('created'))) + '. '
    if row.get('pending'):
        return saved + 'Not used in replies until you choose Use.'
    if _declined(row):
        return saved + ("You chose Don't use, so it is not used in replies. Choose Use if you change your mind. "
                        'It stays listed so the same note is not saved again.')
    if row['state'] == 'active':
        return saved + 'Used in replies.'
    return saved + 'Retired: not used in replies until you choose Use again.'


def lesson_detail(row):
    if row is None:
        return 'Choose a lesson to see the full text and why it learned it.'
    retired = '\nRetired: not used in replies until you choose Use again.' if row['state'] == 'retired' else ''
    text = 'Lesson (' + kind_label(row) + '): ' + safe_text(row['text'], 400) + '\n'
    return text + (from_desktop(row) or why_learned(row) + retired)


def source_label(row):
    if row.get('pending'):
        return DESKTOP + ' · waiting'
    if _declined(row):
        return DESKTOP + " · not used"
    label = DESKTOP if row.get('via') else SOURCE_LABELS.get(row['source'], '')
    return label + (' · retired' if row['state'] == 'retired' else '')


def show_learning_review(companion, value):
    """Lessons list with Teach / Edit / Retire / Use again / Use for everyone; never sends or promotes by itself."""
    notes, rows = (value.get('notes', []), value.get('lessons', [])) if isinstance(value, dict) else (value or [], [])
    window = getattr(companion, 'learning_window', None)
    if window is None or not window.winfo_exists():
        from tkinter.scrolledtext import ScrolledText
        tk, ttk = companion.tk, companion.ttk
        window = tk.Toplevel(companion.panel or companion.root)
        companion.learning_window = window
        window.title('Learning')
        window.geometry('960x720')
        ttk.Label(window, wraplength=920, padding=(12, 12, 12, 4), text=(
            'Lessons shape how replies are written. Your teaching and your own replies apply to everyone. '
            'A coworker\'s reactions apply only to that person and chat until you choose Use for everyone. '
            'Notes saved from Claude Desktop are not used until you choose Use. '
            'Lessons never change permissions, tools, recipients or privacy.')).pack(fill='x')
        frame = ttk.LabelFrame(window, text='Reply lessons', padding=8)
        frame.pack(fill='both', expand=True, padx=12, pady=6)
        tree = ttk.Treeview(frame, columns=('lesson', 'kind', 'source', 'applies', 'learned'), show='headings',
                            height=8, selectmode='browse')
        for column, label, width in (('lesson', 'Lesson', 280), ('kind', 'Type', 120), ('source', 'From', 210),
                                     ('applies', 'Applies to', 220), ('learned', 'Learned', 90)):
            tree.heading(column, text=label)
            tree.column(column, width=width, stretch=column == 'lesson')
        tree.tag_configure('retired', foreground=RETIRED_GREY)   # 5.3:1 on white: readable, clearly not in use.
        tree.tag_configure('empty', foreground=RETIRED_GREY)
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        companion.lesson_tree = tree
        companion.lesson_detail = ttk.Label(window, wraplength=920, padding=(12, 0))
        companion.lesson_detail.pack(fill='x')
        actions = ttk.Frame(window, padding=(12, 6))
        actions.pack(fill='x')
        companion.lesson_buttons = [
            ttk.Button(actions, text='Edit', command=lambda: open_edit(companion)),
            ttk.Button(actions, text='Retire', command=lambda: _retire_or_restore(companion)),
            ttk.Button(actions, text='Use for everyone', command=lambda: _share_or_decline(companion))]
        for button in companion.lesson_buttons:
            button.pack(side='left', padx=(0, 6))
        teach = ttk.LabelFrame(window, text='Teach a lesson', padding=8)
        teach.pack(fill='x', padx=12, pady=6)
        ttk.Label(teach, text='One sentence about how to reply').pack(anchor='w')
        companion.lesson_text_var = tk.StringVar(window)
        entry_row = ttk.Frame(teach)
        entry_row.pack(fill='x', pady=(4, 0))
        companion.lesson_entry = ttk.Entry(entry_row, textvariable=companion.lesson_text_var)
        companion.lesson_entry.pack(side='left', fill='x', expand=True)
        ttk.Label(entry_row, text='Type').pack(side='left', padx=(8, 4))
        companion.lesson_kind_var = tk.StringVar(window, KIND_LABELS['method'])
        ttk.Combobox(entry_row, textvariable=companion.lesson_kind_var, values=[KIND_LABELS[k] for k in lessons.KINDS],
                     state='readonly', width=16).pack(side='left', padx=(0, 6))
        companion.lesson_save = ttk.Button(entry_row, text='Teach', default='active', command=lambda: _save(companion))
        companion.lesson_save.pack(side='left')
        companion.lesson_entry.bind('<Return>', lambda event: _save(companion))
        companion.lesson_status = ttk.Label(window, padding=(12, 0))
        companion.lesson_status.pack(fill='x')
        notes_frame = ttk.LabelFrame(window, text=NOTES_TITLE, padding=8)
        notes_frame.pack(fill='both', expand=True, padx=12, pady=6)
        companion.learning_text = ScrolledText(notes_frame, wrap='word', font=('Segoe UI', 10), height=6, padx=8, pady=6)
        companion.learning_text.pack(fill='both', expand=True)
        ttk.Button(window, text='Forget all learning',
                   command=lambda: confirm_forget(companion)).pack(anchor='e', padx=12, pady=10)
        tree.bind('<<TreeviewSelect>>', lambda event: _chosen(companion))
        window.bind('<Escape>', lambda event: window.withdraw())
        if os.name == 'nt':
            from .desktop_visuals import ICON
            if ICON.exists():
                try:
                    window.iconbitmap(str(ICON))
                except tk.TclError:
                    pass
    companion.lesson_waiting = False
    if isinstance(value, dict) and value.get('done'):
        companion.lesson_status.configure(text=value['done'])
    _fill(companion, rows, notes)
    window.deiconify()
    window.lift()
    if not rows:
        companion.lesson_entry.focus_force()   # After deiconify, so the empty state opens ready to teach.


def learning_error(companion, message):
    """Show a refused lesson change in the Learning window that asked for it."""
    window = getattr(companion, 'learning_window', None)
    if getattr(companion, 'lesson_waiting', False) and window is not None and window.winfo_exists():
        companion.lesson_waiting = False
        companion.lesson_status.configure(text=message)


def _fill(companion, rows, notes):
    tree = companion.lesson_tree
    tree.delete(*tree.get_children())
    companion.lesson_rows = {}
    for row in rows:
        retired = row['state'] == 'retired'
        item = tree.insert('', 'end', tags=('retired',) if retired else (), values=(
            safe_text(row['text'], 400), kind_label(row), source_label(row), applies_to(row),
            local_date(row.get('created_epoch', row.get('created')))))
        companion.lesson_rows[item] = row
    if not rows:
        tree.insert('', 'end', tags=('empty',), values=(EMPTY, '', '', '', ''))   # The empty state lives in the list.
    changed = getattr(companion, 'lesson_changed', None)
    companion.lesson_shown = None
    for item, row in companion.lesson_rows.items():
        if row['id'] == changed:   # The row just changed stays selected, so the result sits beside its new state.
            tree.selection_set(item)
            tree.see(item)
            companion.lesson_shown = changed
    _selected(companion)
    text = companion.learning_text
    text.configure(state='normal')
    text.delete('1.0', 'end')
    if not notes:
        text.insert('end', NOTES_EMPTY + '\n')
    for row in notes:
        text.insert('end', _name(row.get('sender_name'), 'A coworker') + ' · ' + local_date(row['created']) + '\n')
        text.insert('end', safe_text(row['content'], 600) + '\n\n')
    text.configure(state='disabled')


def _current(companion):
    selection = companion.lesson_tree.selection()
    return companion.lesson_rows.get(selection[0]) if selection else None


def _chosen(companion):
    """A different row chosen: the last result no longer describes it."""
    row = _current(companion)
    if (row and row['id']) != getattr(companion, 'lesson_shown', None):
        companion.lesson_shown = row and row['id']
        companion.lesson_status.configure(text='')
    _selected(companion)


def _selected(companion):
    row = _current(companion)
    edit, retire, share = companion.lesson_buttons
    waiting = row is not None and bool(row.get('pending'))   # A Claude Desktop note: the choice is Use or Don't use.
    use = waiting or row is not None and _declined(row)   # Never used yet: Use, not Use again.
    retire.configure(text='Use' if use else 'Use again' if row is not None and row['state'] == 'retired' else 'Retire')
    share.configure(text="Don't use" if waiting else 'Use for everyone')
    for button, enabled in ((edit, row is not None), (retire, row is not None),
                            (share, waiting or row is not None and not row['everyone'] and row['state'] == 'active')):
        button.state(['!disabled'] if enabled else ['disabled'])
    companion.lesson_detail.configure(text=lesson_detail(row) if companion.lesson_rows else EMPTY_DETAIL)


def _submit(companion, payload):
    if companion._command('lesson_action', payload):
        companion.lesson_waiting, companion.lesson_changed = True, payload.get('id')
        companion.lesson_status.configure(text='Saving…')
        return True
    companion.lesson_status.configure(text='Another action is still running. Try again when it finishes.')
    return False


def _retire_or_restore(companion):
    row = _current(companion)
    if row is not None:
        _submit(companion, {'action': 'restore' if row['state'] == 'retired' else 'retire', 'id': row['id']})


def _share_or_decline(companion):
    row = _current(companion)
    if row is not None and row.get('pending'):
        _submit(companion, {'action': 'retire', 'id': row['id']})   # Don't use: kept unapproved, never in replies.
    else:
        _share(companion)


def _share(companion):
    from tkinter import messagebox
    row = _current(companion)
    if row is not None and messagebox.askyesno('Use for everyone', 'Apply this lesson to replies for every coworker '
                                               'and chat?', parent=companion.learning_window):
        _submit(companion, {'action': 'share', 'id': row['id']})


def open_edit(companion):
    """Small modal: the lesson text is editable, its type is shown read-only; Save or Cancel, Enter or Escape."""
    row = _current(companion)
    if row is None:
        return None
    tk, ttk = companion.tk, companion.ttk
    dialog = tk.Toplevel(companion.learning_window)
    dialog.title('Edit lesson')
    dialog.transient(companion.learning_window)
    dialog.resizable(False, False)
    body = ttk.Frame(dialog, padding=12)
    body.pack(fill='both', expand=True)
    ttk.Label(body, text='Lesson').pack(anchor='w')
    text = tk.StringVar(dialog, row['text'])
    entry = ttk.Entry(body, textvariable=text, width=72)
    entry.pack(fill='x', pady=(4, 8))
    if row['state'] == 'retired':   # Edit turns a retired or waiting note on: say so before the owner saves.
        ttk.Label(body, text='Saving also starts using it in replies.').pack(anchor='w', pady=(0, 6))
    ttk.Label(body, text='Type: ' + kind_label(row) + ' (cannot be changed)').pack(anchor='w')
    message = ttk.Label(body, wraplength=520)
    message.pack(anchor='w', pady=(6, 0))
    buttons = ttk.Frame(body)
    buttons.pack(anchor='e', pady=(10, 0))

    def save(event=None):
        value = text.get().strip()
        if not value:
            message.configure(text='Write one sentence about how to reply first.')
        elif _submit(companion, {'action': 'edit', 'id': row['id'], 'text': value}):
            dialog.destroy()
        return 'break'
    ttk.Button(buttons, text='Save and use' if row['state'] == 'retired' else 'Save', default='active',
               command=save).pack(side='left', padx=(0, 6))
    ttk.Button(buttons, text='Cancel', command=dialog.destroy).pack(side='left')
    dialog.bind('<Return>', save)
    dialog.bind('<Escape>', lambda event: dialog.destroy())
    entry.focus_set()
    entry.select_range(0, 'end')
    companion.lesson_dialog = dialog
    try:
        dialog.grab_set()
    except tk.TclError:
        pass   # Not yet viewable; Escape and Cancel still close it.
    return dialog


def _save(companion):
    text = companion.lesson_text_var.get().strip()
    if not text:
        companion.lesson_status.configure(text='Write one sentence about how to reply first.')
        return 'break'
    kind = {label: kind for kind, label in KIND_LABELS.items()}.get(companion.lesson_kind_var.get(), 'method')
    if _submit(companion, {'action': 'teach', 'text': text, 'kind': kind}):
        companion.lesson_text_var.set('')
    return 'break'


def confirm_forget(companion):
    from tkinter import messagebox
    window = getattr(companion, 'learning_window', None)
    parent = window if window is not None and window.winfo_exists() else companion.panel or companion.root
    if messagebox.askyesno('Forget all learning', 'Delete every lesson and stop recalling earlier statements? '
                           'Chat history stays.', parent=parent):
        companion._command('forget_learning')
