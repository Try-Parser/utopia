"""Owner-only state of 'Allow reading attached files': is the separate file-reading sign-in approved?

Read from the cached sign-ins only (the desktop never signs anyone in by itself); the approval runs as its own child
('login --files') in its own vault while chat replies keep running. Coworkers never see these words: when a file is
not read they are only asked to paste the text (attachments.UNREAD_NOTE).
"""
from pathlib import Path

LABEL = 'Read text and Word files attached in approved conversations'
APPROVE = 'Approve file reading'
WAITING = 'Finish sign-in in your browser…'
MESSAGES = {
    'off': ('Off. Attached files are never opened. When on, replies can read the words in text and Word files a coworker '
            'attaches, only if that coworker owns the file. Nothing is saved.'),
    'ready': ('On. Text and Word files up to 2 MB (two per message) are read only when the sender owns them. Only the '
              'words are read, for that reply; nothing is saved.'),
    'waiting': 'Finish signing in in the browser window. Until then coworkers are asked to paste the text.',
    'permission_required': ('Needs approval. Choose Approve file reading and sign in with your Teams account; your '
                            'organization may need to allow it first. Until then coworkers are asked to paste the text.'),
    'wrong_account': ('Approved with a different account. Choose Approve file reading and use the same account as '
                      'Teams chat. Until then coworkers are asked to paste the text.'),
}


def read_file_access(config, state_dir):
    """{'state': ready | permission_required | wrong_account}; never refreshes or rewrites a sign-in."""
    from .attachments import FileAccess
    from .graph import ApiError, FILE_SCOPES, GraphClient, OAuthClient, TokenVault
    try:
        root = Path(state_dir)
        base = GraphClient(OAuthClient(config, TokenVault(root / 'tokens.dpapi')))
        files = GraphClient(OAuthClient({**config, 'graph_scopes': sorted(FILE_SCOPES)}, TokenVault(root / 'file-tokens.dpapi')))
        return {'state': FileAccess(base, files).status()['state']}
    except (ApiError, OSError, ValueError, TypeError):
        return {'state': 'permission_required'}


def file_access_message(access, enabled, waiting=False):
    if enabled is not True:
        return MESSAGES['off']
    state = access.get('state') if isinstance(access, dict) else None
    if waiting and state != 'ready':
        return MESSAGES['waiting']
    return MESSAGES.get(state, MESSAGES['permission_required'])


def file_button(view):
    """(text, enabled) of the approval button, or None once file reading is approved (no button is shown).

    Clickable only while signed in and no sign-in is running.
    """
    if (view.get('file_access') or {}).get('state') == 'ready':
        return None
    signed_in = view.get('signed_in', False) and not view.get('interactive_login_required', True)
    text = WAITING if view.get('files_login_active') else APPROVE
    return text, bool(signed_in and not view.get('login_active'))


def files_sign_in(controller):
    """Start the separate file-reading sign-in (owner action only; a coworker message never starts one)."""
    view = controller.snapshot()
    if controller.login is not None and controller.login.poll() is None:
        return
    if not view['signed_in']:
        raise ValueError('Sign in to Teams chat first, then approve file reading.')
    if view.get('file_access', {}).get('state') == 'ready':
        return
    controller.login = controller._spawn('login', 'login-files', '--files')   # Separate vault: chat keeps running.
    controller.login_kind = 'files'


def build_file_section(companion, parent):
    """The switch, its persistent status line and the approval button (Reply behavior > When to reply)."""
    ttk = companion.ttk
    ttk.Checkbutton(parent, text=LABEL, variable=companion.behavior_vars['attached_files']).pack(anchor='w', pady=(3, 0))
    companion.file_access_note = ttk.Label(parent, text=MESSAGES['off'], wraplength=500)
    companion.file_access_note.pack(fill='x', padx=(24, 0), pady=(2, 4))
    companion.file_access_button = ttk.Button(parent, text=APPROVE, command=lambda: companion._command('files_sign_in'))
    companion.file_access_button.pack(anchor='w', padx=(24, 0), pady=(0, 6))


def render_file_section(companion, view):
    if not hasattr(companion, 'file_access_button'):
        return
    enabled = companion.behavior_vars['attached_files'].get() is True
    button = companion.file_access_button
    companion.file_access_note.configure(
        text=file_access_message(view.get('file_access'), enabled, bool(view.get('files_login_active'))))
    shown = file_button(view)
    if shown is None:
        button.pack_forget()   # Approved: nothing left to do, so no button.
        return
    text, clickable = shown
    button.configure(text=text, state='normal' if clickable and enabled else 'disabled')
    if not button.winfo_manager():
        button.pack(after=companion.file_access_note, anchor='w', padx=(24, 0), pady=(0, 6))
