"""The Local AI section of Reply behavior: who can start work, run time and starting folder."""

# Plain labels for native_trigger_scope (ADR 0042); the owner's default stays 'anyone'.
TRIGGER_SCOPES = {'Anyone in approved chats': 'anyone', 'Only me': 'owner_only'}
TRIGGER_SCOPE_HELP = ('Anyone: every coworker in a chat you approved can ask it to do work. Only me: coworkers still get '
                      'answers, but only your own messages start work such as edits, Jira changes or builds.')


def build_local_ai_section(companion, form):
    """Add the section to the Reply behavior form; its values load and save with the other reply settings."""
    tk, ttk = companion.tk, companion.ttk
    variables = companion.behavior_vars
    companion.behavior_choices['native_trigger_scope'] = TRIGGER_SCOPES
    variables['native_trigger_scope'] = tk.StringVar()
    native = ttk.LabelFrame(form, text='Local AI', padding=12)
    native.pack(fill='x', pady=(0, 12))
    ttk.Label(native, text='Every message is answered by your installed Claude CLI with your tools, MCP connections, skills and project instructions. Three blocks always hold: no deleting local files or folders, no reading credential or secret files, and no merge or push into master/main. Jira, Confluence and Bitbucket work goes through the bot\'s tool server, so the AI never sees a token, and every external write says who asked.', wraplength=500).pack(fill='x', pady=(6, 8))
    ttk.Label(native, text='Who can start work').pack(anchor='w', pady=(10, 4))
    companion.trigger_scope_combo = ttk.Combobox(native, textvariable=variables['native_trigger_scope'],
                                                 values=tuple(TRIGGER_SCOPES), state='readonly')
    companion.trigger_scope_combo.pack(fill='x')
    ttk.Label(native, text=TRIGGER_SCOPE_HELP, wraplength=500).pack(fill='x', pady=(6, 0))
    ttk.Label(native, text='Maximum native run time (60–1,800 seconds)').pack(anchor='w', pady=(10, 4))
    ttk.Spinbox(native, from_=60, to=1800, increment=60,
                textvariable=variables['native_timeout_seconds'], width=9).pack(anchor='w')
    ttk.Label(native, text='Project collection or starting folder (optional)').pack(anchor='w', pady=(10, 4))
    native_folder = ttk.Frame(native)
    native_folder.pack(fill='x')
    ttk.Entry(native_folder, textvariable=variables['native_workspace']).pack(side='left', fill='x', expand=True)
    ttk.Button(native_folder, text='Choose folder…', command=companion._choose_native_workspace).pack(side='left', padx=(6, 0))
    ttk.Button(native_folder, text='Automatic', command=lambda: variables['native_workspace'].set('')).pack(side='left', padx=(6, 0))
    ttk.Label(native, text='Leave this blank to use the local project collection. The agent finds the relevant repository and follows its testing and authentication instructions. Staging checks must report actual assertions and evidence; missing sign-in or another prerequisite is reported as blocked.', wraplength=500).pack(fill='x', pady=(6, 0))
    return native
