"""First-run setup on the existing Tk root; no worker or model is started here."""
import json
import os
from pathlib import Path
import queue
import threading
import uuid
import urllib.parse

from .desktop_org_import import BUTTON as PROFILE_BUTTON, HELP as PROFILE_HELP, import_profile
from .behavior import reply_behavior
from .behavior_settings import behavior_revision
from .behavior_updates import config_edit_lock, read_config_snapshot, atomic_write_config
from .profiles import registration_key, state_directory
from .state import InstanceLock
from .characters import STYLES, character_code, character_picker
from .desktop_visuals import ICON

ASSETS = Path(__file__).resolve().parents[2] / 'apps' / 'teams-assistant' / 'assets'


def _uuid(value):
    try:
        result = uuid.UUID(str(value).strip())
        if not result.int: raise ValueError()
        return str(result)
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Enter valid Application (client) and Directory (tenant) IDs from Microsoft Entra.') from None


def needs_setup(config):
    if not isinstance(config, dict): return True
    if config.get('setup_in_progress') is True:return True
    try:
        _uuid(config.get('client_id')); _uuid(config.get('tenant_id'))
        return False
    except ValueError: return True


def companion_style(config):
    return character_code(config.get('companion_style', '3d'), strict=True)


def _folder(value):
    try:
        path = Path(value).expanduser()
        if (not path.is_absolute() or str(path).startswith(('\\\\','//')) or not path.is_dir()
                or path.is_symlink() or getattr(path, 'is_junction', lambda: False)()
                or any(part in ('.ssh','.aws','.azure','.codex','.claude') for part in path.parts)):
            raise ValueError()
        return str(path.resolve())
    except (TypeError,ValueError,OSError):
        raise ValueError('Choose an existing local project folder, without a link or network path.') from None


def validated_setup(current, values):
    """Validate explicit setup fields while preserving unrelated saved configuration."""
    if not isinstance(current, dict) or not isinstance(values, dict): raise ValueError('Invalid setup settings.')
    client, tenant = _uuid(values.get('client_id')), _uuid(values.get('tenant_id'))
    name = values.get('display_name', '')
    if not isinstance(name, str) or not name.strip(): raise ValueError('Enter the name to use in replies.')
    style = companion_style({'companion_style': values.get('companion_style', '3d')})
    folders = values.get('folders', [])
    if not isinstance(folders, list) or not 1 <= len(folders) <= 20:
        raise ValueError('Choose at least one project folder, and no more than twenty.')
    folders = list(dict.fromkeys(_folder(value) for value in folders))
    data = {**current, 'version': 1, 'client_id': client, 'tenant_id': tenant,
            'provider': 'auto', 'companion_style': style, 'setup_complete': True}
    try:
        _uuid(current.get('client_id'));_uuid(current.get('tenant_id'));old_registration=registration_key(current)
    except ValueError:old_registration=None
    if old_registration and old_registration != registration_key(data):
        data.setdefault('legacy_registration', old_registration)
    previous = {item.get('root'): item for item in current.get('repositories', []) if isinstance(item, dict)}
    data['repositories'] = [dict(previous[folder]) if folder in previous else
                            {'root': folder, 'name': Path(folder).name, 'aliases': []} for folder in folders]
    behavior = dict(current.get('reply_behavior', {}))
    behavior.update(display_name=name, role=values.get('role','Senior software engineer'),
                    length=values.get('length','detailed'))
    for key in ('image_analysis','reactions','selective_replies'):
        behavior[key] = values.get(key, behavior.get(key, True))
    data['reply_behavior'] = behavior
    data['reply_behavior'] = reply_behavior(data)
    data['reply_behavior_revision'] = behavior_revision(data)
    data.setdefault('send_mode','auto'); data.setdefault('poll_seconds',30)
    data.setdefault('pause_on_manual_reply',True); data.setdefault('max_replies_per_cycle',5)
    data.setdefault('allowed_users',[]); data.setdefault('channels',[]); data.setdefault('trusted_work_tenants',[])
    data.setdefault('webhook', {'mode':'automatic','public_url':'','port':8791})
    if 'atlassian_site' in values:
        site = values['atlassian_site'].strip()
        if site:
            parsed = urllib.parse.urlsplit(site)
            if (parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.endswith('.atlassian.net')
                    or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('','/')):
                raise ValueError('Use the HTTPS root address of your Atlassian site.')
            connector = {**current.get('atlassian',{}), 'base_url':site.rstrip('/')}
            env = values.get('atlassian_env','').strip()
            if env:
                file = Path(env).expanduser()
                if not file.is_absolute() or not file.is_file() or file.is_symlink() or getattr(file,'is_junction',lambda:False)():
                    raise ValueError('Choose an existing local Atlassian credential file.')
                connector['env_file'] = str(file.resolve())
            else: connector['env_file'] = ''
            projects = values.get('jira_projects','')
            if not isinstance(projects,str) or len(projects)>200: raise ValueError('Use comma-separated Jira project keys.')
            import re
            keys = [item.strip().upper() for item in projects.split(',') if item.strip()]
            if any(not re.fullmatch(r'[A-Z][A-Z0-9_]{1,20}',item) for item in keys):
                raise ValueError('Use comma-separated Jira project keys.')
            connector['projects'] = list(dict.fromkeys(keys)); connector.setdefault('spaces',[])
            data['atlassian'] = connector
        else: data.pop('atlassian',None)
    # Reuse the existing connection, membership and reply validation.
    from .desktop_controller import validated_settings
    webhook = data['webhook']
    data = validated_settings(data,'auto',data['send_mode'],webhook.get('public_url',''),webhook.get('port',8791),
                              mode=webhook.get('mode','automatic'),reply_behavior=data['reply_behavior'])
    return data


def save_setup(path, values, *, complete=True):
    """Full settings lock order; unknown fields and concurrent edits remain safe."""
    path = Path(path)
    if type(complete) is not bool:raise ValueError('Invalid setup completion state.')
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if path.parent.is_symlink() or getattr(path.parent,'is_junction',lambda:False)():
        raise ValueError('Setup cannot use a linked settings directory.')
    with InstanceLock(path.parent/'worker.lock'):
        with config_edit_lock(path):
            before, current = read_config_snapshot(path) if path.exists() else (None,{})
            data = validated_setup(current,values)
            data['setup_complete']=bool(complete)
            if complete:data.pop('setup_in_progress',None)
            else:data['setup_in_progress']=True
            state_directory(path,data)
            atomic_write_config(path,data,expected_bytes=before)
            return data


class SetupWizard:
    """A four-step native form, reusing the application's existing Tk root."""
    def __init__(self, root, controller, on_complete):
        import tkinter as tk
        from tkinter import ttk
        self.root,self.controller,self.on_complete = root,controller,on_complete
        self.tk,self.ttk = tk,ttk
        self.results=queue.Queue();self.busy=False;self.status_pending=False;self.closed=False;self.step=0;self.signed_in=False;self.login_active=False
        self.signed_registration=None;self.step_generation=0
        self.jobs=queue.Queue()
        self.worker=threading.Thread(target=self._work,daemon=True,name='teams-setup')
        self.worker.start()
        try: current = read_config_snapshot(controller.path)[1]
        except (OSError,ValueError): current={}
        self.current=current
        behavior=reply_behavior(current)
        self.variables={key:tk.StringVar(value=value) for key,value in {
            'display_name':behavior['display_name'],'role':behavior['role'],'client_id':current.get('client_id',''),
            'tenant_id':current.get('tenant_id',''),'companion_style':current.get('companion_style','3d'),
            'length':behavior['length'],'atlassian_site':current.get('atlassian',{}).get('base_url',''),
            'atlassian_env':current.get('atlassian',{}).get('env_file',''),
            'jira_projects':','.join(current.get('atlassian',{}).get('projects',[]))}.items()}
        for key in ('image_analysis','reactions','selective_replies'):
            self.variables[key]=tk.BooleanVar(value=behavior[key])
        self.resume=tk.BooleanVar(value=True)
        self.provider_text=tk.StringVar(value='Detecting installed Codex and Claude…')
        self.folders=[item['root'] for item in current.get('repositories',[]) if isinstance(item,dict) and isinstance(item.get('root'),str)]
        root.title('Set up Utopia Teams Assistant');root.overrideredirect(False)
        height=min(690,max(520,root.winfo_screenheight()-100))
        root.geometry(f'700x{height}');root.minsize(620,min(600,height))
        try:root.iconbitmap(default=str(ASSETS/'logo.ico'))
        except tk.TclError:pass
        self.frame=ttk.Frame(root,padding=24);self.frame.pack(fill='both',expand=True)
        self.heading=ttk.Label(self.frame,font=('Segoe UI',17,'bold'));self.heading.pack(anchor='w')
        self.progress=ttk.Label(self.frame);self.progress.pack(anchor='w',pady=(4,18))
        body_holder=ttk.Frame(self.frame);body_holder.pack(fill='both',expand=True)
        self.canvas=tk.Canvas(body_holder,highlightthickness=0,borderwidth=0)
        scrollbar=ttk.Scrollbar(body_holder,orient='vertical',command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right',fill='y');self.canvas.pack(side='left',fill='both',expand=True)
        self.body=ttk.Frame(self.canvas)
        slot=self.canvas.create_window((0,0),window=self.body,anchor='nw')
        self.body.bind('<Configure>',lambda event:self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>',lambda event:self.canvas.itemconfigure(slot,width=event.width))
        self.canvas.bind('<MouseWheel>',lambda event:self.canvas.yview_scroll(-int(event.delta/120),'units'))
        self.note=ttk.Label(self.frame,text='',wraplength=640);self.note.pack(fill='x',pady=(12,8))
        actions=ttk.Frame(self.frame);actions.pack(fill='x')
        self.back=ttk.Button(actions,text='Back',command=self._back);self.back.pack(side='left')
        self.next=ttk.Button(actions,text='Next',command=self._next);self.next.pack(side='right')
        self._show_step()
        root.bind('<Destroy>',self._destroy,add='+')
        self._submit('providers',self._providers)
        root.after(100,self._poll)

    def _work(self):
        while True:
            task=self.jobs.get()
            if task is None:return
            kind,callback,generation=task
            try:self.results.put((kind,callback(),None,generation))
            except Exception:self.results.put((kind,None,'That step could not finish. Check the entered settings and connection, then try again.',generation))

    def _submit(self,kind,callback):
        if kind=='status':
            if not self.status_pending:self.status_pending=True;self.jobs.put((kind,callback,self.step_generation))
            return
        if self.busy:return
        self.busy=True;self.next.configure(state='disabled');self.back.configure(state='disabled')
        self.jobs.put((kind,callback,self.step_generation))

    @staticmethod
    def _providers():
        from agent_world_providers import ProviderRegistry
        registry=ProviderRegistry()
        return [name.title() for name in ('codex','claude') if registry.command(name)]

    def _entry(self,key,label):
        self.ttk.Label(self.body,text=label).pack(anchor='w',pady=(8,3))
        self.ttk.Entry(self.body,textvariable=self.variables[key]).pack(fill='x')

    def _show_step(self):
        self.step_generation+=1
        for widget in self.body.winfo_children():widget.destroy()
        self.canvas.yview_moveto(0)
        titles=('Your assistant','Connect Microsoft Teams','Project knowledge','Ready to use')
        self.heading.configure(text=titles[self.step]);self.progress.configure(text=f'Step {self.step+1} of 4')
        self.note.configure(text='')
        self.back.configure(state='normal' if self.step else 'disabled')
        self.next.configure(text='Finish' if self.step==3 else 'Next',state='normal')
        if self.step==0:
            self._entry('display_name','Your name in replies');self._entry('role','Your role')
            self.ttk.Label(self.body,text='Choose your chibi').pack(anchor='w',pady=(16,4))
            choices=self.ttk.Frame(self.body);choices.pack(fill='x')
            self.preview_images=character_picker(choices,self.tk,self.ttk,self.variables['companion_style'])
        elif self.step==1:
            self.ttk.Label(self.body,text='Copy these two IDs from your Microsoft Entra app registration. They are not passwords.',wraplength=610).pack(anchor='w')
            self._entry('tenant_id','Directory (tenant) ID');self._entry('client_id','Application (client) ID')
            self.ttk.Label(self.body,text='Microsoft sign-in is offered after your project and reply settings are saved. Your organization may require administrator approval.',wraplength=610).pack(anchor='w',pady=16)
        elif self.step==2:
            self.ttk.Label(self.body,text='Select the local project folders the assistant can investigate.').pack(anchor='w')
            self.folder_list=self.tk.Listbox(self.body,height=5);self.folder_list.pack(fill='x',pady=8)
            for folder in self.folders:self.folder_list.insert('end',folder)
            folder_actions=self.ttk.Frame(self.body);folder_actions.pack(fill='x')
            self.ttk.Button(folder_actions,text='Add project folder',command=self._add_folder).pack(side='left')
            self.ttk.Button(folder_actions,text='Remove selected',command=self._remove_folder).pack(side='left',padx=8)
            self.ttk.Label(self.body,text=PROFILE_HELP,wraplength=610).pack(anchor='w',pady=(16,4))
            self.ttk.Button(self.body,text=PROFILE_BUTTON,command=self._import_profile).pack(anchor='w')
            self._entry('atlassian_site','Atlassian site (optional)');self._entry('atlassian_env','Existing credential file path (optional; no token pasted here)')
            self._entry('jira_projects','Jira project keys, separated by commas (optional)')
            self.ttk.Label(self.body,text='Existing Codex and Claude installations are detected automatically. Existing work connectors are preserved.',wraplength=610).pack(anchor='w',pady=12)
            self.ttk.Label(self.body,textvariable=self.provider_text,wraplength=610).pack(anchor='w')
        else:
            self.ttk.Label(self.body,text='Choose how the assistant responds. You can change these later in Reply behavior.',wraplength=610).pack(anchor='w')
            self.ttk.Label(self.body,textvariable=self.provider_text,wraplength=610).pack(anchor='w',pady=6)
            self.ttk.Label(self.body,text='Answer length').pack(anchor='w',pady=(12,3))
            self.ttk.Combobox(self.body,textvariable=self.variables['length'],values=('short','balanced','detailed'),state='readonly').pack(fill='x')
            for key,label in (('image_analysis','Analyze images shared in approved conversations'),('reactions','Use a reaction when it fits'),('selective_replies','Stay quiet when no response is needed')):
                self.ttk.Checkbutton(self.body,text=label,variable=self.variables[key]).pack(anchor='w',pady=6)
            self.signin=self.ttk.Button(self.body,text='Save and sign in to Microsoft',command=self._sign_in);self.signin.pack(anchor='w',pady=(18,8))
            self.signin_note=self.ttk.Label(self.body,text='Sign-in has not been checked yet.',wraplength=610);self.signin_note.pack(anchor='w')
            self.ttk.Checkbutton(self.body,text='Start automatic replies when I finish',variable=self.resume).pack(anchor='w',pady=(18,4))
            self.ttk.Label(self.body,text='The assistant answers approved work-account DMs and explicit mentions. It uses your local provider and project context; personal files and credentials remain protected.',wraplength=610).pack(anchor='w',pady=10)

    def _values(self):
        return {**{key:var.get() for key,var in self.variables.items()},'folders':list(self.folders)}

    def _add_folder(self):
        from tkinter import filedialog
        value=filedialog.askdirectory(parent=self.root,title='Choose a project folder')
        if value and value not in self.folders:
            try:value=_folder(value)
            except ValueError as error:self.note.configure(text=str(error));return
            self.folders.append(value);self.folder_list.insert('end',value)

    def _remove_folder(self):
        selected=self.folder_list.curselection()
        if selected:
            self.folders.pop(selected[0]);self.folder_list.delete(selected[0])

    def _import_profile(self):
        """Fill the work settings from the team owner's profile file after the owner reviews each change."""
        if self.busy or self.login_active:return
        message,saved=import_profile(self.root,self.tk,self.ttk,self.controller.path)
        if saved is not None:
            self.current=saved;atlassian=saved.get('atlassian',{})
            self.variables['atlassian_site'].set(atlassian.get('base_url',''))
            self.variables['atlassian_env'].set(atlassian.get('env_file',''))
            self.variables['jira_projects'].set(','.join(atlassian.get('projects',[])))
            self._show_step()
        self.note.configure(text=message)

    def _back(self):
        if not self.busy and not self.login_active and self.step:self.step-=1;self._show_step()

    def _next(self):
        if self.busy or self.login_active:return
        try:
            if self.step==0:
                if not self.variables['display_name'].get().strip():raise ValueError('Enter the name to use in replies.')
                probe={'reply_behavior':{'display_name':self.variables['display_name'].get(),'role':self.variables['role'].get()}}
                reply_behavior(probe);companion_style({'companion_style':self.variables['companion_style'].get()})
            elif self.step==1:
                _uuid(self.variables['client_id'].get());_uuid(self.variables['tenant_id'].get())
            elif self.step==2:validated_setup(self.current,self._values())
            else:
                proposed=validated_setup(self.current,self._values())
                if self.resume.get() and (not self.signed_in or self.signed_registration!=registration_key(proposed)):
                    raise ValueError('Sign in to Microsoft first, or turn off starting automatic replies to finish setup offline.')
                values=self._values();self._submit('finish',lambda:save_setup(self.controller.path,values));return
            self.step+=1;self._show_step()
        except ValueError as error:self.note.configure(text=str(error))

    def _sign_in(self):
        values=self._values()
        try:validated_setup(self.current,values)
        except ValueError as error:self.note.configure(text=str(error));return
        def begin():
            save_setup(self.controller.path,values,complete=False)
            self.controller.sign_in()
            return self.controller.snapshot()
        self.signin.configure(state='disabled');self.signin_note.configure(text='Opening Microsoft sign-in. Complete sign-in in the browser; if requested, ask your administrator to approve this app.')
        self._submit('signin',begin)

    def _poll(self):
        if self.closed:return
        try:
            while True:
                kind,value,error,generation=self.results.get_nowait()
                if kind=='status':self.status_pending=False
                else:self.busy=False
                # A snapshot can complete after Back destroyed the sign-in widgets.
                # Never let an old page update a newer page, even after returning.
                if kind in ('signin','status') and (self.step!=3 or generation!=self.step_generation):continue
                self.back.configure(state='normal' if self.step and not self.busy else 'disabled')
                self.next.configure(state='disabled' if self.busy else 'normal')
                if error:
                    self.note.configure(text=error)
                    if self.step==3:self.signin.configure(state='normal')
                elif kind=='finish':
                    self.closed=True;self.jobs.put(None);self.frame.destroy();self.on_complete(bool(self.resume.get()));return
                elif kind=='providers':
                    self.provider_text.set('Installed: '+', '.join(value)+'. The assistant chooses automatically.' if value else
                        'No installed Codex or Claude found yet. Install and sign in to one before starting replies.')
                elif kind in ('signin','status'):
                    self.signed_in=bool(value.get('signed_in') and not value.get('interactive_login_required'))
                    active=value.get('login_active')
                    self.login_active=bool(active)
                    self.signed_registration=value.get('behavior_registration') if self.signed_in else None
                    self.back.configure(state='disabled' if active or self.busy else 'normal')
                    self.next.configure(state='disabled' if active or self.busy else 'normal')
                    self.signin.configure(text='Signed in' if self.signed_in else 'Signing in…' if active else 'Save and sign in to Microsoft',state='disabled' if self.signed_in or active else 'normal')
                    self.signin_note.configure(text='Microsoft sign-in is saved on this PC.' if self.signed_in else 'Complete Microsoft sign-in in your browser. Administrator approval may be required.' if active else 'Sign-in is not complete. If Microsoft asks for approval, contact your tenant administrator and try again.')
        except queue.Empty:pass
        if self.step==3 and not self.busy and self.controller.path.exists():
            self._submit('status',self.controller.snapshot)
        self.root.after(750,self._poll)

    def close(self):
        if not self.closed:self.closed=True;self.jobs.put(None)

    def _destroy(self,event):
        if event.widget==self.root:self.close()


class ConnectionActivation:
    """The small Teams connection window shown after Start; a mixin of desktop.Companion."""
    def _show_activation(self):
        from tkinter.scrolledtext import ScrolledText
        self._dismiss_activation()
        tk, ttk = self.tk, self.ttk
        window = self.activation_window = tk.Toplevel(self.root)
        window.withdraw()
        window.title('Teams connection')
        if os.name == 'nt':
            try:
                window.iconbitmap(str(ICON))
            except tk.TclError:
                pass
        window.protocol('WM_DELETE_WINDOW', self._dismiss_activation)
        window.bind('<Escape>', lambda event: self._dismiss_activation())
        self.activation_geometry = self.activation_applied = None
        self.activation_desired=(int(460*self.scale),int(300*self.scale))
        frame = ttk.Frame(window, padding=20)
        frame.pack(fill='both', expand=True)
        self.activation_label = ttk.Label(frame, text='Connecting Teams…', font=('Segoe UI', 12, 'bold'), wraplength=420)
        self.activation_label.pack(anchor='w', pady=(0, 4))
        # Status line for the companion's speech when the bubble has no room beside this panel.
        self.activation_note = ttk.Label(frame, text='', wraplength=420)
        self.activation_note.pack(anchor='w', pady=(0, 8))
        self.activation_progress = ttk.Progressbar(frame, mode='indeterminate')
        self.activation_progress.pack(fill='x', pady=(0, 10))
        self.activation_progress.start(16)
        self.activation_running = True
        self.activation_started = self.clock()
        self.activation_details = ScrolledText(frame, height=6, wrap='word', font=('Segoe UI', 9),
                                               bg='#ffffff', fg='#202339', takefocus=True)
        self.activation_details.pack(fill='both', expand=True, pady=(0, 12))
        self.activation_details.insert('end', 'Starting the local connection. You can hide this window while it works.')
        self.activation_details.configure(state='disabled')
        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        ttk.Button(actions, text='View connection', command=lambda: self.show_panel('Connection')).pack(side='left')
        ttk.Button(actions, text='Settings', command=lambda: self.show_panel('Settings')).pack(side='left', padx=6)
        ttk.Button(actions, text='Hide', command=self._dismiss_activation).pack(side='right')
        self.activation_signature = None
        # Beside the character, never over it or its bubble; re-placed on resize and character moves.
        self._anchor_notification()
        window.deiconify()
        window.bind('<Configure>', lambda event: event.widget is window and self.root.after_idle(self._anchor_notification))

    def _dismiss_activation(self):
        self._cancel('activation_close_job')
        if self.activation_window is not None:
            self.activation_progress.stop()
            self.activation_running = False
            self.activation_window.destroy()
            self.activation_window = None
            self._anchor_notification()     # the bubble may return to its preferred side
        self.activation_signature = None

    def _activation_error(self, message, heading='The connection needs attention'):
        if self.activation_window is None:
            return
        self._cancel('activation_close_job')
        self.activation_progress.stop()
        self.activation_running = False
        self.activation_label.configure(text=heading)
        self.activation_details.configure(state='normal')
        self.activation_details.delete('1.0', 'end')
        self.activation_details.insert('end', message+'\n\nOpen Settings to check the connection and Microsoft sign-in.')
        self.activation_details.configure(state='disabled')

    def _update_activation(self, view):
        if self.activation_window is None:
            return
        diagnostics = view.get('diagnostics', 'Waiting for a connection update.')
        if diagnostics != self.activation_signature:
            self.activation_signature = diagnostics
            self.activation_details.configure(state='normal')
            self.activation_details.delete('1.0', 'end')
            self.activation_details.insert('end', diagnostics)
            self.activation_details.configure(state='disabled')
        if view.get('connection_failed') or view['label'] == 'Could not start' or view['error']:
            heading = view.get('connection_phase', 'The connection needs attention') if view.get('connection_failed') else 'The connection needs attention'
            self._activation_error(view['error'] or view['bubble'], heading)
        elif view['label'] in ('Listening', 'Working') and view['active'] and view['fresh']:
            self.activation_label.configure(text='Connected')
            self.activation_progress.stop()
            self.activation_running = False
            if self.activation_close_job is None:
                self.activation_close_job = self.root.after(2000, self._activation_finished)
        elif not view['active'] and self.clock()-self.activation_started >= 5:
            self._activation_error('Replies are paused. Choose Start replies when you are ready.')
        else:
            self._cancel('activation_close_job')
            self.activation_label.configure(text=view.get('connection_phase', view['label']) if view['active'] else 'Starting the local connection…')
            if not self.activation_running:
                self.activation_progress.start(16)
                self.activation_running = True

    def _activation_finished(self):
        self.activation_close_job = None
        self._dismiss_activation()
