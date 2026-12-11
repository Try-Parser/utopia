"""Import organization profile: the button in Settings and the setup wizard, and its review dialog."""
from .org_profile_import import (CREDENTIAL_NOTE, NOTHING_IMPORTED, ProfileImportError, apply_import, describe,
                                 prepare_import)

TITLE = 'Import organization profile'
BUTTON = 'Import organization profile…'
HELP = ('If your team owner shared an organization profile file, import it to fill in the work settings '
        '(Jira, Bitbucket, Jenkins and organization names). You review every change before it is saved.')
CANCELLED = NOTHING_IMPORTED
SAFE_NOTE = 'Nothing else changes. ' + CREDENTIAL_NOTE
UNCHANGED = 'This profile matches your current settings. Nothing changed.'


def choose_profile_file(parent):
    from tkinter import filedialog
    return filedialog.askopenfilename(parent=parent, title='Choose the organization profile file',
                                      filetypes=(('Organization profile', '*.json'), ('All files', '*.*')))


def review_changes(parent, tk, ttk, text):
    """Modal review: the full list of changes, Import or Cancel. Focus starts on Cancel; Escape cancels."""
    dialog = tk.Toplevel(parent)
    dialog.title(TITLE)
    dialog.transient(parent)
    dialog.resizable(True, True)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill='both', expand=True)
    ttk.Label(body, text='Review before importing', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
    listing = ttk.Frame(body)
    listing.pack(fill='both', expand=True, pady=(8, 8))
    changes = tk.Text(listing, wrap='word', width=72, height=min(18, text.count('\n') + 2), relief='flat',
                      font=('Segoe UI', 10), padx=8, pady=6)
    scrollbar = ttk.Scrollbar(listing, orient='vertical', command=changes.yview)
    changes.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side='right', fill='y')
    changes.pack(side='left', fill='both', expand=True)
    changes.insert('1.0', text)
    changes.configure(state='disabled')
    # Fixed above the buttons so it is read without scrolling the list of changes.
    ttk.Label(body, text=SAFE_NOTE, wraplength=520, justify='left').pack(anchor='w', pady=(0, 12))
    actions = ttk.Frame(body)
    actions.pack(fill='x')
    answer = {'import': False}

    def finish(value):
        answer['import'] = value
        dialog.grab_release()
        dialog.destroy()

    cancel = ttk.Button(actions, text='Cancel', command=lambda: finish(False))
    cancel.pack(side='right')
    confirm = ttk.Button(actions, text='Import', command=lambda: finish(True))
    confirm.pack(side='right', padx=(0, 8))
    for button, value in ((cancel, False), (confirm, True)):
        button.bind('<Return>', lambda _event, value=value: finish(value))
    dialog.bind('<Escape>', lambda _event: finish(False))
    dialog.protocol('WM_DELETE_WINDOW', lambda: finish(False))
    dialog.update_idletasks()
    dialog.grab_set()
    cancel.focus_set()
    dialog.wait_window()
    return answer['import']


def import_profile(parent, tk, ttk, config_path, *, choose=choose_profile_file, review=review_changes):
    """Choose a profile, show every change, write only after Import. Returns (message, saved config or None)."""
    chosen = choose(parent)
    if not chosen:
        return CANCELLED, None
    try:
        plan = prepare_import(config_path, chosen)
        if not plan.changes:
            return UNCHANGED, None
        if not review(parent, tk, ttk, describe(plan)):
            return CANCELLED, None
        return 'Imported: ' + ', '.join(plan.groups) + '.', apply_import(config_path, plan)
    except ProfileImportError as error:
        return str(error), None
    except (OSError, ValueError):
        return 'The settings could not be saved. Try again. ' + NOTHING_IMPORTED, None


def add_profile_import(companion, frame):
    """The Settings tab section: heading, plain help, the button and its result beside it."""
    ttk = companion.ttk
    ttk.Label(frame, text='Organization profile', font=('Segoe UI', 12, 'bold')).pack(anchor='w', pady=(8, 0))
    ttk.Label(frame, text=HELP, wraplength=520).pack(fill='x', pady=(4, 6))
    row = ttk.Frame(frame)
    row.pack(fill='x', pady=(0, 12))
    companion.profile_import_button = ttk.Button(row, text=BUTTON, command=lambda: _settings_import(companion))
    companion.profile_import_button.pack(side='left')
    companion.profile_import_status = ttk.Label(row, text='', wraplength=330, justify='left')
    companion.profile_import_status.pack(side='left', padx=(10, 0))


def _settings_import(companion):
    message, saved = import_profile(companion.panel, companion.tk, companion.ttk, companion.queue.controller.path)
    if saved is not None:
        running = bool((companion.view or {}).get('active'))
        message += ' Restart replies to use it.' if running else ' Replies use it when they start.'
        companion.queue.submit('snapshot')
    companion.profile_import_status.configure(text=message)
