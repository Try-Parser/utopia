"""The Reply behavior tab: load, edit, validate and save reply preferences (and Save settings, which carries them).

A mixin of desktop.Companion; Tk runs on the main thread and saves go through the controller queue.
"""
from .behavior import reply_behavior as normalized_reply_behavior
from .behavior_settings import behavior_revision, behavior_save_enabled
from .desktop_learning import confirm_forget, show_learning_review
from .desktop_local_ai import build_local_ai_section
from .desktop_files import build_file_section, render_file_section

# The reply settings this tab shows (build_local_ai_section adds native_trigger_scope). Everything else in
# reply_behavior (budgets, allowlists, owner ids, model order) is not on the form and keeps its saved value.
FORM_TEXT_KEYS = ('display_name', 'role', 'assistant_name', 'tone', 'length', 'clarification', 'acknowledgement_mode',
                  'acknowledgement_text', 'acknowledgement_delay', 'memory_turns', 'native_timeout_seconds',
                  'native_workspace')
FORM_SWITCHES = ('direct_messages', 'group_mentions', 'channel_mentions', 'general_chat', 'acknowledgement',
                 'daily_activity', 'image_analysis', 'attached_files', 'reactions', 'selective_replies', 'conversation_learning', 'owner_briefings',
                 'discover_channels', 'web_research', 'jira_comments', 'code_edits', 'project_checks',
                 'confluence_edits', 'jira_comment_writes', 'jira_issue_writes', 'pr_reviews')


def quit_status(view):
    """The Quit line: it promises the offline summary only while owner briefings are on (default on)."""
    settings = (view or {}).get('settings') if isinstance(view, dict) else None
    behavior = settings.get('reply_behavior') if isinstance(settings, dict) else None
    briefed = not isinstance(behavior, dict) or behavior.get('owner_briefings', True) is not False
    return ('Stopping… Replies are off until you open the app again' +
            ("; after 30 minutes or more off, you'll get a summary of what came in." if briefed else '.'))


def chat_login_active(view):
    return bool(view.get('login_active') and not view.get('channel_login_active') and not view.get('files_login_active'))


class BehaviorDraft:
    """Keep the submitted baseline separate from edits made during a save."""
    def __init__(self):
        self.baseline = self.revision = self.registration = None
        self.submitted = None
        self.error = ''

    @property
    def saving(self):
        return self.submitted is not None

    def dirty(self, signature):
        return self.baseline is not None and signature != self.baseline

    def load(self, signature, revision, registration):
        self.baseline, self.revision, self.registration = signature, revision, registration
        self.submitted, self.error = None, ''

    def begin(self, signature):
        self.submitted, self.error = signature, ''

    def saved(self, signature, revision, registration):
        self.load(signature, revision, registration)

    def failed(self, message):
        self.submitted, self.error = None, message


class ReplyBehaviorTab:
    def _make_behavior_tab(self):
        from tkinter.scrolledtext import ScrolledText
        tk, ttk = self.tk, self.ttk
        self.behavior_tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(self.behavior_tab, text='Reply behavior')
        header = ttk.Frame(self.behavior_tab)
        header.pack(fill='x', pady=(0, 6))
        ttk.Label(header, text='How replies should sound', font=('Segoe UI', 12, 'bold')).pack(side='left')
        self.behavior_save_button = ttk.Button(header, text='Save changes', command=self._save_behavior)
        self.behavior_save_button.pack(side='right')
        self.behavior_discard_button = ttk.Button(header, text='Discard edits', command=self._discard_behavior)
        self.behavior_discard_button.pack(side='right', padx=(6, 6))
        self.behavior_message = ttk.Label(self.behavior_tab,
            text='Changes apply before the next reply, without reconnecting Teams.', wraplength=530)
        self.behavior_message.pack(fill='x', pady=(0, 10))
        canvas = self.behavior_canvas = tk.Canvas(self.behavior_tab, highlightthickness=0)
        scrollbar = ttk.Scrollbar(self.behavior_tab, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        form = ttk.Frame(canvas, padding=(0, 0, 10, 16))
        slot = canvas.create_window((0, 0), window=form, anchor='nw')
        form.bind('<Configure>', lambda event: canvas.configure(scrollregion=canvas.bbox('all')))
        def follow_width(event):   # A note wraps inside the width it is given, whatever its section and indent.
            event.widget.configure(wraplength=max(180, event.width))
        def resize(event):
            canvas.itemconfigure(slot, width=event.width)
            def fit(parent):
                for child in parent.winfo_children():
                    if child.winfo_class() == 'TLabel' and child.winfo_manager() == 'pack' and child.pack_info().get('fill') == 'x':
                        child.bind('<Configure>', follow_width)
                    elif child.winfo_class() == 'TLabel':
                        child.configure(wraplength=max(180, event.width-36))
                    fit(child)
            fit(form)
            self.behavior_message.configure(wraplength=max(180, event.width-16))
        canvas.bind('<Configure>', resize)
        self.behavior_choices = {
            'tone': {'Natural': 'natural', 'Professional': 'professional', 'Direct': 'direct'},
            'length': {'Short': 'short', 'Balanced': 'balanced', 'Detailed': 'detailed'},
            'clarification': {'Answer the supported part first': 'answer_first', 'Ask when more information is needed': 'ask_when_needed'},
            'acknowledgement_mode': {'Natural': 'natural', 'Exact text': 'fixed'},
        }
        self.behavior_vars = {key: tk.StringVar() for key in FORM_TEXT_KEYS}
        for key in FORM_SWITCHES:
            self.behavior_vars[key] = tk.BooleanVar()
        voice = ttk.LabelFrame(form, text='Identity and voice', padding=12)
        voice.pack(fill='x', pady=(0, 12))
        for key, label in (('display_name', 'Your name (optional)'), ('role', 'Your role')):
            ttk.Label(voice, text=label).pack(anchor='w', pady=(6, 4))
            ttk.Entry(voice, textvariable=self.behavior_vars[key]).pack(fill='x')
        ttk.Label(voice, text='Leave your name blank to use your signed-in Microsoft display name. Set your role and tone here, then describe your personality in the reply-style instructions below. Replies stay truthful about automation when asked.', wraplength=500).pack(fill='x', pady=(6, 8))
        ttk.Label(voice, text='Assistant name').pack(anchor='w', pady=(6, 4))
        self.assistant_name_entry = ttk.Entry(voice, textvariable=self.behavior_vars['assistant_name'])
        self.assistant_name_entry.pack(fill='x')   # The voice bar's 'Change name' focuses it.
        ttk.Label(voice, text='Say this name to talk to the assistant. Use 1 to 30 letters and spaces.',
                  wraplength=500).pack(fill='x', pady=(6, 8))
        for key, label in (('tone', 'Tone'), ('length', 'Answer length'), ('clarification', 'When information is missing')):
            ttk.Label(voice, text=label).pack(anchor='w', pady=(8, 4))
            ttk.Combobox(voice, textvariable=self.behavior_vars[key], values=tuple(self.behavior_choices[key]), state='readonly').pack(fill='x')
        build_local_ai_section(self, form)
        permissions = ttk.LabelFrame(form, text='Task permissions', padding=12)
        permissions.pack(fill='x', pady=(0, 12))
        for key, label in (('web_research', 'Search public web'),
                           ('jira_comments', 'Read Jira comments'),
                           ('code_edits', 'Edit files in selected work folders'),
                           ('project_checks', 'Run isolated Python checks'),
                           ('confluence_edits', 'Fill my own rows and sections on Confluence pages'),
                           ('jira_comment_writes', 'Post Jira comments as me'),
                           ('jira_issue_writes', 'Create, update and move Jira tickets as me (never closed, never assigned to me)'),
                           ('pr_reviews', 'Review, comment on and approve pull requests as me (never merge or decline)')):
            ttk.Checkbutton(permissions, text=label, variable=self.behavior_vars[key]).pack(anchor='w', pady=3)
        ttk.Label(permissions, text='In controlled mode, research is enabled by default; optional edits and isolated Python checks require selected work folders below. In native mode, these choices describe the requested task while native access controls the CLI permissions. A staging test does not authorize deployment or publishing changes.', wraplength=500).pack(fill='x', pady=(6, 8))
        scope = ttk.LabelFrame(form, text='When to reply', padding=12)
        scope.pack(fill='x', pady=(0, 12))
        for key, label in (('direct_messages', 'Direct messages'), ('group_mentions', 'Mentions in group and meeting chats'),
                           ('channel_mentions', 'Mentions in approved work channels'),
                           ('discover_channels', 'Find my approved work channels automatically (requires channel access)'),
                           ('general_chat', 'Everyday questions and casual conversation'),
                           ('daily_activity', 'Daily work updates and standups'),
                           ('image_analysis', 'Read and analyze images shared in approved conversations'),
                           ('reactions', 'Use emoji reactions when an acknowledgement fits'),
                           ('selective_replies', 'Choose when to reply, react or stay quiet'),
                           ('owner_briefings', 'Brief me in my private chat: mornings, after the app was off, and when someone waits')):
            ttk.Checkbutton(scope, text=label, variable=self.behavior_vars[key]).pack(anchor='w', pady=3)
            if key == 'image_analysis':
                build_file_section(self, scope)   # Attached files sit right after images.
        ttk.Label(scope, text='A real @mention gets a written reply. Automatic channel discovery uses Microsoft membership and approved work identities; it needs additional Microsoft permission. Personal and unapproved conversations stay excluded.', wraplength=500).pack(fill='x', pady=(6, 8))
        ttk.Label(scope, text='Previous exchanges to remember in the same conversation (1–10)').pack(anchor='w', pady=(6, 4))
        ttk.Spinbox(scope, from_=1, to=10, textvariable=self.behavior_vars['memory_turns'], width=8).pack(anchor='w')
        ttk.Checkbutton(scope, text='Learn useful context from earlier conversations',
                        variable=self.behavior_vars['conversation_learning']).pack(anchor='w', pady=(12, 4))
        ttk.Label(scope, text='Recalls relevant corrections and project/testing context from the same person and chat beyond recent exchanges, including useful delivered native outcomes. Remembered observations are rechecked before claiming a current result. Existing history retention still applies.', wraplength=500).pack(fill='x')
        learning_actions = ttk.Frame(scope)
        learning_actions.pack(fill='x', pady=(6, 4))
        ttk.Button(learning_actions, text='Review learning',
                   command=lambda: self._command('review_learning')).pack(side='left')
        ttk.Button(learning_actions, text='Forget all learning',
                   command=lambda: confirm_forget(self)).pack(side='left', padx=6)
        ttk.Checkbutton(scope, text='Send a quick acknowledgement for slow answers', variable=self.behavior_vars['acknowledgement']).pack(anchor='w', pady=(12, 4))
        ttk.Label(scope, text='Acknowledgement style').pack(anchor='w', pady=(4, 4))
        self.acknowledgement_mode_combo = ttk.Combobox(scope, textvariable=self.behavior_vars['acknowledgement_mode'],
            values=tuple(self.behavior_choices['acknowledgement_mode']), state='readonly')
        self.acknowledgement_mode_combo.pack(fill='x')
        self.acknowledgement_help = ttk.Label(scope, text='', wraplength=500)
        self.acknowledgement_help.pack(fill='x', pady=(6, 4))
        self.fixed_acknowledgement_frame = ttk.Frame(scope)
        ttk.Label(self.fixed_acknowledgement_frame, text='Exact text (up to 240 characters)').pack(anchor='w', pady=(4, 4))
        self.acknowledgement_text_entry = ttk.Entry(self.fixed_acknowledgement_frame,
            textvariable=self.behavior_vars['acknowledgement_text'])
        self.acknowledgement_text_entry.pack(fill='x')
        self.behavior_vars['acknowledgement_mode'].trace_add('write', self._update_acknowledgement_mode)
        self._update_acknowledgement_mode()
        ttk.Label(scope, text='Wait before acknowledging (0–60 seconds)').pack(anchor='w', pady=(8, 4))
        ttk.Spinbox(scope, from_=0, to=60, textvariable=self.behavior_vars['acknowledgement_delay'], width=8).pack(anchor='w')
        teaching = ttk.LabelFrame(form, text='Teach your reply style', padding=12)
        teaching.pack(fill='x', pady=(0, 12))
        ttk.Label(teaching, text='Instructions (up to 4,000 characters)', wraplength=500).pack(anchor='w', pady=(0, 4))
        self.behavior_instructions = ScrolledText(teaching, height=5, wrap='word', font=('Segoe UI', 10))
        self.behavior_instructions.pack(fill='x')
        self._watch_behavior_text(self.behavior_instructions)
        ttk.Label(teaching, text='Describe your voice, level of detail and preferred way to clarify questions. These preferences cannot override privacy or invent evidence.', wraplength=500).pack(fill='x', pady=(6, 10))
        ttk.Label(teaching, text='Examples: show an incoming message and the reply you prefer (up to five pairs).', wraplength=500).pack(fill='x', pady=(0, 8))
        self.behavior_examples_frame = ttk.Frame(teaching)
        self.behavior_examples_frame.pack(fill='x')
        self.behavior_examples = []
        self.add_example_button = ttk.Button(teaching, text='Add an example', command=self._add_behavior_example)
        self.add_example_button.pack(anchor='w', pady=(8, 0))
        knowledge = ttk.LabelFrame(form, text='Project knowledge and action folders', padding=12)
        knowledge.pack(fill='x', pady=(0, 12))
        ttk.Label(knowledge, text='Configured project folders (always included)').pack(anchor='w', pady=(0, 4))
        self.configured_folders_text = ScrolledText(knowledge, height=3, wrap='word', font=('Segoe UI', 9), takefocus=True)
        self.configured_folders_text.pack(fill='x', pady=(0, 10))
        self.configured_folders_text.configure(state='disabled')
        self.work_folders_note = ttk.Label(knowledge, text='', wraplength=500)
        self.work_folders_note.pack(fill='x', pady=(0, 6))
        self.work_folders_list = tk.Listbox(knowledge, height=5, exportselection=False, font=('Segoe UI', 9))
        self.work_folders_list.pack(fill='x')
        folder_scroll = ttk.Scrollbar(knowledge, orient='horizontal', command=self.work_folders_list.xview)
        self.work_folders_list.configure(xscrollcommand=folder_scroll.set)
        folder_scroll.pack(fill='x')
        folder_actions = ttk.Frame(knowledge)
        folder_actions.pack(fill='x', pady=(6, 8))
        self.add_folder_button = ttk.Button(folder_actions, text='Add folder…', command=self._add_work_folder)
        self.add_folder_button.pack(side='left')
        self.remove_folder_button = ttk.Button(folder_actions, text='Remove', command=self._remove_work_folder)
        self.remove_folder_button.pack(side='left', padx=6)
        self.behavior_work_folders = []
        self.behavior_fallback_folders = []
        ttk.Label(knowledge, text='Existing configured projects remain readable. Select up to 20 additional work folders for local work context. Controlled-mode edits and checks are limited to these folders; an empty list allows no controlled actions. Native mode follows the selected CLI access and starting folder above.', wraplength=500).pack(fill='x', pady=(0, 8))
        ttk.Label(knowledge, text='Investigations search approved local work, current session activity and configured sources such as Jira and Datadog. Personal files, credentials and raw sessions stay protected. Role and personality instructions cannot grant additional permissions.', wraplength=500).pack(fill='x')
        for variable in self.behavior_vars.values():
            variable.trace_add('write', self._behavior_changed)
        self._render_behavior_state()

    def _update_acknowledgement_mode(self, *args):
        fixed = self.behavior_vars['acknowledgement_mode'].get() == 'Exact text'
        self.fixed_acknowledgement_frame.pack_forget()
        if fixed:
            self.fixed_acknowledgement_frame.pack(fill='x', after=self.acknowledgement_help)
        self.acknowledgement_help.configure(text=(
            'Uses your exact wording when an acknowledgement is needed. It does not confirm that work is finished.' if fixed else
            'Writes a brief acknowledgement suited to the question and your voice, without repeating the same canned phrase. Your exact text is retained for later use.'))

    def _show_learning_review(self, value):
        """Owner-only local review and lesson edits (desktop_learning); never sends or promotes by itself."""
        show_learning_review(self, value)

    def _load_behavior(self, behavior, fallback_folders):
        self.behavior_loading = True
        try:
            for key, variable in self.behavior_vars.items():
                value = behavior[key]
                if key in self.behavior_choices:
                    value = next(label for label, code in self.behavior_choices[key].items() if code == value)
                variable.set(value)
            self.behavior_instructions.delete('1.0', 'end')
            self.behavior_instructions.insert('1.0', behavior['instructions'])
            self.behavior_instructions.edit_modified(False)
            for item in self.behavior_examples:
                item['frame'].destroy()
            self.behavior_examples = []
            for example in behavior['examples']:
                self._add_behavior_example(example)
            self.add_example_button.configure(state='disabled' if len(self.behavior_examples) >= 5 else 'normal')
            self.behavior_work_folders = list(behavior.get('work_folders', []))
            self.behavior_fallback_folders = list(fallback_folders)
            self._refresh_work_folders()
            self.behavior_draft.load(self._behavior_signature(),
                behavior_revision({'reply_behavior': behavior}),
                self.view.get('behavior_registration') if self.view else None)
        finally:
            self.behavior_loading = False
        self._render_behavior_state()

    def _behavior_signature(self):
        return (tuple((key, variable.get()) for key, variable in sorted(self.behavior_vars.items())),
                self.behavior_instructions.get('1.0', 'end-1c'),
                tuple((item['incoming'].get('1.0', 'end-1c'),
                       item['preferred_reply'].get('1.0', 'end-1c')) for item in self.behavior_examples),
                tuple(self.behavior_work_folders))

    def _watch_behavior_text(self, widget):
        def changed(_event=None):
            if widget.edit_modified():
                widget.edit_modified(False)
                self._behavior_changed()
        widget.bind('<<Modified>>', changed, add='+')

    def _behavior_changed(self, *args):
        if not self.behavior_loading:
            self.behavior_draft.error = ''
            self._render_behavior_state()

    def _render_behavior_state(self):
        if not hasattr(self, 'behavior_save_button') or not hasattr(self, 'behavior_work_folders'):
            return
        view = self.view or {}
        render_file_section(self, view)
        dirty = self.behavior_draft.dirty(self._behavior_signature())
        login = chat_login_active(view)
        enabled = behavior_save_enabled(dirty=dirty, active=bool(view.get('active')),
                                       login=login, saving=self.behavior_draft.saving)
        self.behavior_save_button.configure(state='normal' if enabled else 'disabled')
        self.behavior_discard_button.configure(state='normal' if dirty and not login and not self.behavior_draft.saving else 'disabled')
        conflict = dirty and (self.behavior_draft.revision != view.get('behavior_revision')
                             or self.behavior_draft.registration != view.get('behavior_registration'))
        if self.behavior_draft.saving:
            message = 'Saving reply preferences…'
        elif self.behavior_draft.error:
            message = self.behavior_draft.error
        elif login:
            message = 'Wait for Microsoft sign-in to finish before saving reply behavior.'
        elif conflict:
            message = 'Saved settings changed elsewhere. Discard edits to reload them before saving.'
        elif dirty:
            message = 'Unsaved changes. Save applies them before the next reply, without reconnecting Teams.'
        elif view.get('behavior_reload_error'):
            message = view['behavior_reload_error']
        elif view.get('active') and view.get('applied_behavior_revision') == self.behavior_draft.revision:
            message = 'Saved and active.'
        elif view.get('active'):
            message = 'Saved. The next reply will use these preferences; a reply already in progress keeps its original settings.'
        else:
            message = 'All changes saved. These preferences will be used when replies start.'
        self.behavior_message.configure(text=message)

    def _discard_behavior(self):
        if self.view and not self.behavior_draft.saving and not chat_login_active(self.view):
            self._load_behavior(self.view['settings']['reply_behavior'], self.view.get('work_folders_fallback', []))

    def _save_behavior(self):
        view = self.view or {}
        signature = self._behavior_signature()
        if not behavior_save_enabled(dirty=self.behavior_draft.dirty(signature),
                active=bool(view.get('active')), login=chat_login_active(view),
                saving=self.behavior_draft.saving):
            return
        try:
            preferences = self._collect_behavior()
        except ValueError as error:
            self.behavior_draft.failed(str(error))
            self._render_behavior_state()
            return
        self.behavior_draft.begin(signature)
        payload = {'preferences': preferences, 'signature': signature,
                   'expected_registration': self.behavior_draft.registration,
                   'expected_revision': self.behavior_draft.revision}
        if not self._command('save_behavior', payload):
            self.behavior_draft.failed('Another settings action is pending. Please try saving again.')
        self._render_behavior_state()

    def _add_behavior_example(self, example=None):
        from tkinter.scrolledtext import ScrolledText
        if len(self.behavior_examples) >= 5:
            return
        ttk = self.ttk
        frame = ttk.LabelFrame(self.behavior_examples_frame, text='Example', padding=8)
        frame.pack(fill='x', pady=(0, 8))
        ttk.Label(frame, text='Incoming message (up to 1,000 characters)').pack(anchor='w')
        incoming = ScrolledText(frame, height=2, wrap='word', font=('Segoe UI', 10))
        incoming.pack(fill='x', pady=(4, 8))
        self._watch_behavior_text(incoming)
        ttk.Label(frame, text='Preferred reply (up to 2,000 characters)').pack(anchor='w')
        reply = ScrolledText(frame, height=3, wrap='word', font=('Segoe UI', 10))
        reply.pack(fill='x', pady=(4, 6))
        self._watch_behavior_text(reply)
        item = {'frame': frame, 'incoming': incoming, 'preferred_reply': reply}
        self.behavior_examples.append(item)
        ttk.Button(frame, text='Remove example', command=lambda: self._remove_behavior_example(item)).pack(anchor='w')
        if example:
            incoming.insert('1.0', example['incoming'])
            reply.insert('1.0', example['preferred_reply'])
        incoming.edit_modified(False)
        reply.edit_modified(False)
        self.add_example_button.configure(state='disabled' if len(self.behavior_examples) >= 5 else 'normal')
        self._behavior_changed()

    def _remove_behavior_example(self, item):
        self.behavior_examples.remove(item)
        item['frame'].destroy()
        self.add_example_button.configure(state='normal')
        self._behavior_changed()

    def _refresh_work_folders(self):
        custom = bool(self.behavior_work_folders)
        self.configured_folders_text.configure(state='normal')
        self.configured_folders_text.delete('1.0', 'end')
        self.configured_folders_text.insert('1.0', '\n'.join(self.behavior_fallback_folders) or 'No configured project folders.')
        self.configured_folders_text.configure(state='disabled')
        self.work_folders_list.delete(0, 'end')
        for folder in self.behavior_work_folders:
            self.work_folders_list.insert('end', folder)
        self.work_folders_note.configure(text='Additional work folders (optional)')
        self.remove_folder_button.configure(state='normal' if custom else 'disabled')
        self.add_folder_button.configure(state='disabled' if len(self.behavior_work_folders) >= 20 else 'normal')
        self._behavior_changed()

    def _add_work_folder(self):
        from tkinter import filedialog
        if len(self.behavior_work_folders) >= 20:
            return
        folder = filedialog.askdirectory(parent=self.panel, title='Choose a project work folder', mustexist=True)
        if folder and folder.casefold() not in {value.casefold() for value in self.behavior_work_folders}:
            self.behavior_work_folders.append(folder)
            self._refresh_work_folders()

    def _choose_native_workspace(self):
        from tkinter import filedialog
        folder = filedialog.askdirectory(parent=self.panel, title='Choose a project collection or starting folder', mustexist=True)
        if folder:
            self.behavior_vars['native_workspace'].set(folder)

    def _remove_work_folder(self):
        selected = self.work_folders_list.curselection()
        if selected and self.behavior_work_folders:
            self.behavior_work_folders.pop(selected[0])
            self._refresh_work_folders()

    def _collect_behavior(self):
        values = {key: variable.get() for key, variable in self.behavior_vars.items()}
        for key, choices in self.behavior_choices.items():
            if values[key] not in choices:
                raise ValueError('Choose one of the listed reply styles.')
            values[key] = choices[values[key]]
        try:
            for key in ('acknowledgement_delay', 'memory_turns', 'native_timeout_seconds'):
                values[key] = int(values[key])
        except ValueError:
            raise ValueError('Use whole numbers for reply timing, native run limit and conversation memory.') from None
        values['instructions'] = self.behavior_instructions.get('1.0', 'end-1c')
        values['examples'] = []
        for item in self.behavior_examples:
            incoming = item['incoming'].get('1.0', 'end-1c')
            reply = item['preferred_reply'].get('1.0', 'end-1c')
            if incoming.strip() or reply.strip():
                if not incoming.strip() or not reply.strip():
                    raise ValueError('Each example needs both an incoming message and a preferred reply.')
                values['examples'].append({'incoming': incoming, 'preferred_reply': reply})
        values['work_folders'] = list(self.behavior_work_folders)
        normalized = normalized_reply_behavior({'reply_behavior': values})   # Validates every field on the form.
        # Only the keys the form owns: the save merges them over the saved section (merge_behavior_settings).
        return {key: normalized[key] for key in values}

    def _save_settings(self):
        if self.behavior_draft.saving:
            return
        try:
            values = {key: variable.get() for key, variable in self.settings.items()}
            if 'companion_style' in values:
                values['companion_style'] = {'3D':'3d', 'Classic':'classic'}.get(values['companion_style'], values['companion_style'])
            values['reply_behavior'] = self._collect_behavior()
            values['_behavior_signature'] = self._behavior_signature()
        except ValueError as error:
            self.settings_message.configure(text=str(error))
            self.behavior_message.configure(text=str(error))
            return
        self.behavior_draft.begin(values['_behavior_signature'])
        if not self._command('save', values):
            self.behavior_draft.failed('Another settings action is pending. Please try saving again.')
        self._render_behavior_state()
