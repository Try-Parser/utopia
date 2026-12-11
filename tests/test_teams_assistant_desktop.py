"""Offline companion/controller coverage; actual Windows/Tk use is separate."""
from datetime import datetime, timezone
import json
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import (APP_USER_MODEL_ID, BehaviorDraft, Companion, DesktopController, ControllerQueue,
    active_history_row, desktop_arguments, display_sender, message_notification,
    photo_visible_bounds, clean_character_photo, initial_character_position, companion_style,
    set_taskbar_identity, channel_access_message)
from teams_assistant.desktop_controller import save_settings, summarize, validated_settings
from teams_assistant.desktop_diagnostics import read_history, safe_text
from teams_assistant.desktop_supervisor import CLI
from teams_assistant.desktop_visuals import clamp_position, clamp_visual_position
from teams_assistant.privacy import WITHHELD
from teams_assistant.behavior import reply_behavior as normalized_reply_behavior
from teams_assistant.state import Store
from teams_assistant.state import InstanceLock
from teams_assistant.profiles import registration_key, state_directory
from teams_assistant.desktop_visuals import motion_frame
from teams_assistant.behavior_settings import behavior_revision
from teams_assistant.behavior_updates import config_edit_lock


def config():
    return {'provider': 'auto', 'send_mode': 'auto',
            'client_id': '11111111-1111-4111-8111-111111111111',
            'tenant_id': '22222222-2222-4222-8222-222222222222',
            'webhook': {'public_url': '', 'port': 8791, 'mode': 'manual'},
            'accounts': {'approved': True}, 'repositories': [{'name': 'Example project'}],
            'future_setting': {'preserve': 1}}


class Child:
    pid = 45000
    def __init__(self):
        self.returncode = None
        self.terminated = False
        self.killed = False
    def poll(self):
        return self.returncode
    def terminate(self):
        self.terminated = True
        self.returncode = 0
    def kill(self):
        self.killed = True
        self.returncode = -1
    def wait(self, timeout=None):
        return self.returncode


class DraftValue:
    def __init__(self, value):self.value=value
    def get(self, *args):return self.value
    def set(self, value):self.value=value


class DraftWidget:
    def __init__(self):self.options={}
    def configure(self, **options):self.options.update(options)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'config.json'
        self.path.write_text(json.dumps(config()), encoding='utf-8')
        self.now = 1000
        self.child = Child()
        self.commands = []
        def spawn(argv, **options):
            self.commands.append((argv, options))
            return self.child
        self.controller = DesktopController(self.path, clock=lambda: self.now, popen=spawn)
        # Filesystem-only provider discovery is unrelated to these fixtures.
        self.controller.provider_checked = 1000
        self.controller.provider_note = 'Fixture provider'
        self.addCleanup(self.controller.close)

    def ready(self):
        value = config()
        value['webhook']['public_url'] = 'https://relay.example.com/notifications'
        self.path.write_text(json.dumps(value), encoding='utf-8')
        return value

    def status(self, **values):
        value = {'at': datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                 'running': True, 'pid': self.child.pid, 'state': 'listening',
                 'connection': {'state': 'running'}}
        value.update(values)
        (self.path.parent / 'status.json').write_text(json.dumps(value), encoding='utf-8')

    def test_import_is_headless_and_configuration_needs_connection(self):
        view = self.controller.snapshot()
        self.assertEqual(view['label'], 'Connection required')
        self.assertFalse(view['can_start'])
        self.assertEqual(view['history'], [])
        self.assertFalse(self.commands)
        with self.assertRaises(ValueError):
            self.controller.start()
        self.assertFalse(self.commands)

    def test_learning_review_and_forget_are_private_and_preserve_delivery_history(self):
        self.assertEqual(self.controller.review_learning(), [])
        self.controller.forget_learning()
        self.assertFalse((self.path.parent/'delivery.sqlite3').exists())
        store=Store(self.path.parent/'delivery.sqlite3',clock=lambda:self.now)
        self.addCleanup(store.close)
        store.ingest_event('chat:a',[{'id':'one','sender':'coworker','sender_name':'Work colleague',
            'question':'WEB billing means recurring subscriptions.',
            'created':datetime.fromtimestamp(self.now-10,timezone.utc).isoformat(),
            'destination':{'kind':'chat','chat_id':'chat:a'}}])
        key=store.db.execute('SELECT key FROM messages').fetchone()[0]
        store.update(key,'sent',reply='Received.',response_id='answer-one',reply_route='project')
        rows=self.controller.review_learning()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['content'],'WEB billing means recurring subscriptions.')
        self.assertNotIn('chat:a',str(rows))
        original=store.get(key)
        self.controller.forget_learning()
        self.assertEqual(self.controller.review_learning(),[])
        self.assertEqual(store.get(key),original)
        self.assertEqual(store.sent_ids('chat:a'),{'answer-one'})
        self.assertFalse(self.commands)

    def test_status_running_flag_alone_is_never_health_evidence(self):
        self.ready()
        self.status()
        self.assertEqual(self.controller.snapshot()['label'], 'Stopped')

    def test_owned_worker_command_is_fixed_and_start_waits_for_fresh_status(self):
        self.ready()
        self.status(at=datetime.fromtimestamp(900, timezone.utc).isoformat())
        self.controller.start()
        self.assertEqual(self.commands[0][0][1:], [str(CLI), '--config', str(self.path), 'run'])
        self.assertEqual(self.commands[0][1]['stdin'], subprocess.DEVNULL)
        self.assertEqual(self.controller.snapshot()['label'], 'Starting')
        self.status()
        self.assertEqual(self.controller.snapshot()['label'], 'Listening')
        self.status(pid=45001)
        self.assertEqual(self.controller.snapshot()['label'], 'Starting')
        self.status()
        self.now += 121
        self.assertEqual(self.controller.snapshot()['label'], 'No recent update')

    def test_healthy_pid_must_be_verified_before_external_worker_is_active(self):
        self.ready()
        self.status()
        with patch('teams_assistant.desktop_controller._windows_worker', return_value=999):
            view = self.controller.snapshot()
            self.assertTrue(view['active'])
            self.assertFalse(view['owned'])
            self.assertFalse(view['can_start'])
            with self.assertRaises(ValueError):
                self.controller.sign_in()
        self.controller.stop()
        self.assertFalse(self.child.terminated)

    def test_actual_cli_starting_envelope_waits_for_confirmed_notification_connection(self):
        self.ready()
        self.controller.start()
        self.status(started_at=datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                    state='starting', connection=None, delivery={}, degraded=[], transport='webhook', mode='auto')
        self.assertEqual(self.controller.snapshot()['label'], 'Starting')
        for connection in (None, {}, {'state': 'starting'}):
            with self.subTest(connection=connection):
                self.status(state='listening', connection=connection)
                self.assertEqual(self.controller.snapshot()['label'], 'Starting')
        for connection in ({'state': 'failed'}, {'state': 'degraded'},
                           {'state': 'running', 'error': 'Fixture connection unavailable'}):
            with self.subTest(connection=connection):
                self.status(state='listening', connection=connection)
                self.assertEqual(self.controller.snapshot()['label'], 'Needs attention')
        self.status(state='failed', running=False, connection=None)
        self.assertEqual(self.controller.snapshot()['label'], 'Needs attention')
        self.status(state='listening', connection={'state': 'running'}, degraded=['Fixture source unavailable'])
        self.assertEqual(self.controller.snapshot()['label'], 'Needs attention')
        self.status(state='listening', connection={'state': 'running'}, degraded=[])
        self.assertEqual(self.controller.snapshot()['label'], 'Listening')

    def test_connected_worker_moves_from_starting_to_working_then_listening(self):
        self.ready()
        self.controller.start()
        for state, connection, expected in (
                ('starting', None, 'Starting'),
                ('answering', {'state': 'running'}, 'Working'),
                ('listening', {'state': 'running'}, 'Listening')):
            with self.subTest(state=state):
                self.status(state=state, connection=connection)
                view = self.controller.snapshot()
                self.assertEqual(view['label'], expected)
                self.assertTrue(view['active'])
                self.assertTrue(view['fresh'])
                self.assertFalse(view['can_start'])
                if state == 'answering':
                    self.assertIn('History', view['bubble'])
                    self.assertNotIn('connecting', view['bubble'])

    def test_answering_preserves_degraded_stopped_and_unconfirmed_connection_states(self):
        self.ready()
        self.controller.start()
        for overrides, expected in (
                ({'degraded': ['Fixture source unavailable']}, 'Needs attention'),
                ({'connection': {'state': 'failed'}}, 'Needs attention'),
                ({'connection': {'state': 'degraded'}}, 'Needs attention'),
                ({'connection': {'state': 'stopped'}}, 'Needs attention'),
                ({'connection': {'state': 'running', 'error': 'Fixture connection unavailable'}}, 'Needs attention'),
                ({'running': False}, 'Stopped'),
                ({'state': 'stopped'}, 'Stopped'),
                ({'connection': None}, 'Starting'),
                ({'connection': {}}, 'Starting'),
                ({'connection': {'state': 'starting'}}, 'Starting')):
            with self.subTest(overrides=overrides):
                self.status(**{'state': 'answering', **overrides})
                view = self.controller.snapshot()
                self.assertEqual(view['label'], expected)
                self.assertFalse(view['can_start'])

    def test_answering_requires_a_fresh_report_from_the_verified_worker(self):
        self.ready()
        self.controller.start()
        self.status(state='answering', pid=self.child.pid+1)
        self.assertEqual(self.controller.snapshot()['label'], 'Starting')
        self.status(state='answering')
        self.assertEqual(self.controller.snapshot()['label'], 'Working')
        self.now += 121
        view = self.controller.snapshot()
        self.assertEqual(view['label'], 'No recent update')
        self.assertFalse(view['fresh'])
        self.assertFalse(view['can_start'])
        self.child.returncode = 0
        self.assertEqual(self.controller.snapshot()['label'], 'Stopped')

    def test_activation_finishes_for_a_connected_worker_already_answering(self):
        for label in ('Listening', 'Working'):
            with self.subTest(label=label):
                companion = Companion.__new__(Companion)
                companion.root = mock.Mock()
                companion.activation_window = object()
                companion.activation_signature = 'Fixture diagnostics'
                companion.activation_label = DraftWidget()
                companion.activation_progress = mock.Mock()
                companion.activation_running = True
                companion.activation_close_job = None
                companion._update_activation({'label': label, 'active': True, 'fresh': True,
                    'diagnostics': 'Fixture diagnostics', 'error': ''})
                self.assertEqual(companion.activation_label.options['text'], 'Connected')
                companion.activation_progress.stop.assert_called_once_with()
                self.assertFalse(companion.activation_running)
                companion.root.after.assert_called_once_with(2000, companion._activation_finished)

    def test_snapshot_diagnostics_expose_fixed_phase_labels_and_distinguish_recovery_from_auth_failure(self):
        self.ready()
        self.controller.start()
        self.status(phase='reconnecting', state='recovering', connection={'state': 'disconnected'})
        view = self.controller.snapshot()
        self.assertEqual(view['connection_phase'], 'Reconnecting')
        self.assertTrue(view['connection_busy'])
        self.assertFalse(view['connection_failed'])
        self.assertIn('Webhooks', view['diagnostics'])
        self.assertNotIn(config()['client_id'], view['diagnostics'])
        self.assertNotIn(config()['tenant_id'], view['diagnostics'])
        self.status(phase='authentication_required', state='failed', connection={'state': 'failed'})
        view = self.controller.snapshot()
        self.assertEqual(view['connection_phase'], 'Microsoft sign-in needs attention')
        self.assertTrue(view['connection_failed'])
        self.assertFalse(view['connection_busy'])
        self.controller.stop()
        view = self.controller.snapshot()
        self.assertEqual(view['connection_phase'], 'Replies paused')
        self.assertFalse(view['connection_failed'])

    def test_private_settings_preserve_unrelated_fields_and_validate_webhook(self):
        result = save_settings(self.path, 'codex', 'draft', 'https://relay.example.com/callback', '8792')
        self.assertEqual(result['future_setting'], config()['future_setting'])
        self.assertEqual(result['accounts'], config()['accounts'])
        self.assertEqual(result['repositories'], config()['repositories'])
        self.assertEqual(json.loads(self.path.read_text()), result)
        self.assertEqual(result['webhook']['port'], 8792)
        self.assertFalse(self.path.with_name('config.json.desktop-new').exists())

    def test_reply_preferences_save_atomically_with_other_settings_and_reject_invalid_updates(self):
        preferences = {'display_name': 'Example Engineer', 'tone': 'direct', 'memory_turns': 8,
                       'instructions': 'Answer the supported part first.',
                       'examples': [{'incoming': 'Any update?', 'preferred_reply': 'I will check the current evidence.'}],
                       'work_folders': ['/workspace/example-project']}
        saved = save_settings(self.path, 'auto', 'draft', '', 8791, reply_behavior=preferences)
        self.assertEqual(saved['reply_behavior']['tone'], 'direct')
        self.assertEqual(saved['reply_behavior']['memory_turns'], 8)
        self.assertEqual(saved['reply_behavior']['examples'], preferences['examples'])
        self.assertEqual(saved['reply_behavior_revision'],behavior_revision(saved))
        self.assertTrue(saved['reply_behavior']['direct_messages'])
        self.assertEqual(saved['future_setting'], config()['future_setting'])
        self.assertEqual(self.controller.snapshot()['settings']['reply_behavior'], saved['reply_behavior'])
        before = self.path.read_bytes()
        for invalid in ({'tone': 'unlisted'}, {'memory_turns': 11}, {'direct_messages': 'false'},
                        {'instructions': 'x'*4001}, {'work_folders': ['relative/project']}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                save_settings(self.path, 'auto', 'auto', '', 8791, reply_behavior=invalid)
        self.assertEqual(self.path.read_bytes(), before)

    def test_existing_project_fallback_does_not_turn_into_an_oversized_explicit_folder_list(self):
        value = config()
        value['repositories'] = [{'name': 'Project '+str(i), 'root': '/workspace/project-'+str(i)} for i in range(100)]
        self.path.write_text(json.dumps(value), encoding='utf-8')
        view = self.controller.snapshot()
        self.assertEqual(len(view['work_folders_fallback']), 100)
        self.assertEqual(view['settings']['reply_behavior']['work_folders'], [])
        save_settings(self.path, 'auto', 'auto', '', 8791, reply_behavior=view['settings']['reply_behavior'])
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved['reply_behavior']['work_folders'], [])
        self.assertEqual(saved['repositories'], value['repositories'])

    def test_acknowledgement_style_roundtrips_and_legacy_custom_text_remains_exact(self):
        legacy = {**json.loads(self.path.read_text(encoding='utf-8')),   # A saved custom text with no style.
                  'reply_behavior': {'acknowledgement_text': 'I will review the available evidence.'}}
        self.path.write_text(json.dumps(legacy), encoding='utf-8')
        self.assertEqual(self.controller.snapshot()['settings']['reply_behavior']['acknowledgement_mode'], 'fixed')
        preferred = {'acknowledgement_mode': 'natural'}   # A save merges over the saved section.
        saved = save_settings(self.path, 'auto', 'auto', '', 8791, reply_behavior=preferred)
        self.assertEqual(saved['reply_behavior']['acknowledgement_mode'], 'natural')
        self.assertEqual(saved['reply_behavior']['acknowledgement_text'], 'I will review the available evidence.')
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            save_settings(self.path, 'auto', 'auto', '', 8791, reply_behavior={**preferred, 'acknowledgement_mode': 'unknown'})
        self.assertEqual(self.path.read_bytes(), before)

    def test_registration_settings_isolate_history_and_preserve_original_files(self):
        original=config()
        path=self.path.parent/'delivery.sqlite3'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT)')
            db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?)',('old','Original registration question','Original answer','sent','2026-01-02','codex'))
        token=self.path.parent/'tokens.dpapi';token.write_bytes(b'synthetic-encrypted-placeholder')
        before=path.read_bytes()
        changed=save_settings(self.path,'auto','auto','',8791,
            client_id='33333333-3333-4333-8333-333333333333',tenant_id=original['tenant_id'])
        self.assertEqual(changed['legacy_registration'],registration_key(original))
        new_state=state_directory(self.path,changed)
        self.assertNotEqual(new_state,self.path.parent)
        self.assertEqual(self.controller.snapshot()['history'],[])
        self.assertFalse((new_state/'tokens.dpapi').exists())
        self.assertEqual(token.read_bytes(),b'synthetic-encrypted-placeholder')
        self.assertEqual(path.read_bytes(),before)
        save_settings(self.path,'auto','auto','',8791,client_id=original['client_id'],tenant_id=original['tenant_id'])
        self.assertEqual(self.controller.snapshot()['history'][0]['question'],'Original registration question')

    def test_invalid_registration_and_relay_mode_never_write_settings(self):
        before=self.path.read_bytes()
        for options in ({'client_id':'not-an-id','tenant_id':config()['tenant_id']},
                        {'client_id':config()['client_id'],'tenant_id':''}, {'mode':'shell'},
                        {'reduced_motion':'false'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                save_settings(self.path,'auto','auto','',8791,**options)
        self.assertEqual(self.path.read_bytes(),before)

    def test_tenant_change_validates_existing_trust_policy_before_atomic_save(self):
        value=config()
        value['trusted_work_tenants']=[{'tenant_id':'33333333-3333-4333-8333-333333333333','email_domains':['work.example']}]
        self.path.write_text(json.dumps(value),encoding='utf-8')
        before=self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'approved tenant rules'):
            save_settings(self.path,'auto','auto','',8791,client_id=value['client_id'],tenant_id=value['trusted_work_tenants'][0]['tenant_id'])
        self.assertEqual(self.path.read_bytes(),before)
        self.assertNotIn('legacy_registration',json.loads(self.path.read_text()))

    def test_global_worker_lock_and_active_signin_block_settings_save(self):
        values={'provider':'auto','send_mode':'auto','public_url':'','port':8791}
        before=self.path.read_bytes()
        with InstanceLock(self.path.parent/'worker.lock'), self.assertRaises(ValueError):
            self.controller.save(values)
        self.controller.login=self.child
        with self.assertRaises(ValueError):self.controller.save(values)
        self.assertEqual(self.path.read_bytes(),before)

    def test_behavior_only_save_works_with_active_worker_and_preserves_connection_identity(self):
        original=self.ready();self.controller.start();self.status()
        before=self.controller.snapshot()
        preferences={**before['settings']['reply_behavior'],'length':'detailed'}
        with InstanceLock(self.path.parent/'worker.lock'):
            saved=self.controller.save_behavior(preferences,
                expected_registration=before['behavior_registration'],expected_revision=before['behavior_revision'])
        self.assertEqual(saved['reply_behavior']['length'],'detailed')
        self.assertEqual({key:value for key,value in saved.items() if key not in ('reply_behavior','reply_behavior_revision')},original)
        self.assertFalse(self.child.terminated);self.assertEqual(len(self.commands),1)
        self.status(applied_behavior_revision=behavior_revision(saved))
        after=self.controller.snapshot()
        self.assertTrue(after['active']);self.assertEqual(after['applied_behavior_revision'],behavior_revision(saved))

    def test_behavior_save_rejects_stale_revision_and_login_without_changing_file(self):
        before=self.controller.snapshot()
        preferences={**before['settings']['reply_behavior'],'length':'detailed'}
        self.controller.save_behavior(preferences,expected_revision=before['behavior_revision'])
        saved_bytes=self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'changed elsewhere'):
            self.controller.save_behavior({**preferences,'length':'short'},expected_revision=before['behavior_revision'])
        self.controller.login=self.child
        with self.assertRaisesRegex(ValueError,'sign-in'):
            self.controller.save_behavior(preferences)
        self.assertEqual(self.path.read_bytes(),saved_bytes)

    def test_full_save_serializes_with_behavior_edits(self):
        before=self.path.read_bytes()
        with config_edit_lock(self.path),self.assertRaisesRegex(ValueError,'saved elsewhere'):
            save_settings(self.path,'auto','draft','',8791)
        self.assertEqual(self.path.read_bytes(),before)

    def behavior_form(self, *, active=True):
        companion=Companion.__new__(Companion)
        view=self.controller.snapshot();view['active']=active
        preferences=view['settings']['reply_behavior']
        companion.view=view;companion.behavior_loading=False;companion.behavior_draft=BehaviorDraft()
        companion.behavior_choices={'length':{'Short':'short','Balanced':'balanced','Detailed':'detailed'}}
        companion.behavior_vars={key:DraftValue(value) for key,value in preferences.items()
            if key not in ('instructions','examples','work_folders')}
        companion.behavior_vars['length'].set('Balanced')
        companion.behavior_instructions=DraftValue(preferences['instructions'])
        companion.behavior_examples=[];companion.behavior_work_folders=[]
        companion.behavior_save_button=DraftWidget();companion.behavior_discard_button=DraftWidget()
        companion.behavior_message=DraftWidget()
        companion.settings={'client_id':DraftValue('UNSAVED_CONNECTION_DRAFT'),'public_url':DraftValue('UNSAVED_RELAY_DRAFT')}
        companion.behavior_draft.load(companion._behavior_signature(),view['behavior_revision'],view['behavior_registration'])
        companion.commands=[]
        companion._command=lambda command,payload=None:companion.commands.append((command,payload)) or True
        return companion

    def test_active_behavior_form_save_is_dirty_only_and_ignores_connection_draft(self):
        form=self.behavior_form();form._render_behavior_state()
        self.assertEqual(form.behavior_save_button.options['state'],'disabled')
        form.behavior_vars['length'].set('Detailed');form._behavior_changed()
        self.assertEqual(form.behavior_save_button.options['state'],'normal')
        form._save_behavior()
        self.assertEqual(form.behavior_save_button.options['state'],'disabled')
        command,payload=form.commands[0]
        self.assertEqual(command,'save_behavior');self.assertEqual(payload['preferences']['length'],'detailed')
        self.assertNotIn('client_id',payload);self.assertNotIn('public_url',payload)
        self.assertEqual(form.settings['client_id'].get(),'UNSAVED_CONNECTION_DRAFT')

    def test_channel_discovery_edit_can_save_while_optional_consent_is_pending(self):
        form=self.behavior_form()
        form.view.update(login_active=True,channel_login_active=True)
        form.behavior_vars['discover_channels'].set(True)
        form._behavior_changed()
        self.assertEqual(form.behavior_save_button.options['state'],'normal')
        form._save_behavior()
        self.assertEqual(form.commands[0][0],'save_behavior')
        self.assertTrue(form.commands[0][1]['preferences']['discover_channels'])

    def test_permission_toggles_follow_dirty_state_and_preserve_persona_draft(self):
        for key in ('web_research', 'jira_comments', 'code_edits', 'project_checks'):
            with self.subTest(key=key):
                form = self.behavior_form()
                original = form.behavior_vars[key].get()
                form._render_behavior_state()
                self.assertEqual(form.behavior_save_button.options['state'], 'disabled')
                form.behavior_vars[key].set(not original)
                form._behavior_changed()
                self.assertEqual(form.behavior_save_button.options['state'], 'normal')
                form.behavior_vars[key].set(original)
                form._behavior_changed()
                self.assertEqual(form.behavior_save_button.options['state'], 'disabled')
                form.behavior_vars[key].set(not original)
                form.behavior_vars['role'].set('Senior engineer and teammate')
                form.behavior_instructions.set('Be direct and friendly.')
                form.behavior_work_folders.append('/workspace/selected-project')
                form._save_behavior()
                command, payload = form.commands[0]
                self.assertEqual(command, 'save_behavior')
                self.assertEqual(payload['preferences'][key], not original)
                self.assertEqual(payload['preferences']['role'], 'Senior engineer and teammate')
                self.assertEqual(payload['preferences']['instructions'], 'Be direct and friendly.')
                self.assertEqual(payload['preferences']['work_folders'], ['/workspace/selected-project'])
                self.assertEqual(form.behavior_save_button.options['state'], 'disabled')

    def test_native_workspace_picker_and_cancel_preserve_the_draft(self):
        form = self.behavior_form()
        form.panel = object()
        ask = mock.Mock(return_value='/workspace/project-collection')
        with patch.dict(sys.modules, {'tkinter': SimpleNamespace(filedialog=SimpleNamespace(askdirectory=ask))}):
            form._choose_native_workspace()
            self.assertEqual(form.behavior_vars['native_workspace'].get(), '/workspace/project-collection')
            ask.assert_called_once_with(parent=form.panel,
                title='Choose a project collection or starting folder', mustexist=True)
            form._behavior_changed()
            self.assertEqual(form.behavior_save_button.options['state'], 'normal')
            ask.return_value = ''
            form._choose_native_workspace()
            self.assertEqual(form.behavior_vars['native_workspace'].get(), '/workspace/project-collection')

    def test_invalid_native_run_limit_preserves_editable_draft(self):
        form = self.behavior_form()
        form.behavior_vars['native_timeout_seconds'].set('not a number')
        form._behavior_changed()
        form._save_behavior()
        self.assertEqual(form.commands, [])
        self.assertEqual(form.behavior_save_button.options['state'], 'normal')
        self.assertIn('whole numbers', form.behavior_message.options['text'])

    def test_all_behavior_form_components_change_the_saved_baseline(self):
        changes=[lambda c:c.behavior_vars['daily_activity'].set(False),
                 lambda c:c.behavior_instructions.set('Explain the supported changes.'),
                 lambda c:c.behavior_examples.append({'incoming':DraftValue('Update?'),'preferred_reply':DraftValue('Current work…')}),
                 lambda c:c.behavior_work_folders.append('/workspace/work-notes')]
        for change in changes:
            with self.subTest(change=change):
                form=self.behavior_form();change(form);form._behavior_changed()
                self.assertEqual(form.behavior_save_button.options['state'],'normal')
                form.view['login_active']=True;form._render_behavior_state()
                self.assertEqual(form.behavior_save_button.options['state'],'disabled')

    def test_invalid_behavior_draft_keeps_save_clickable_with_validation_message(self):
        form=self.behavior_form();form.behavior_vars['memory_turns'].set('')
        form._behavior_changed();form._save_behavior()
        self.assertEqual(form.commands,[]);self.assertFalse(form.behavior_draft.saving)
        self.assertEqual(form.behavior_save_button.options['state'],'normal')
        self.assertIn('whole numbers',form.behavior_message.options['text'])

    def test_async_saved_result_preserves_later_edits_and_moves_only_submitted_baseline(self):
        form=self.behavior_form();form.behavior_vars['length'].set('Detailed');form._save_behavior()
        payload=form.commands[0][1]
        form.behavior_instructions.set('A newer instruction typed while saving.');form._behavior_changed()
        form.events=queue.Queue();form.queue=SimpleNamespace(results=queue.Queue())
        form.root=SimpleNamespace(after=lambda *args:None)
        revision=behavior_revision({'reply_behavior':payload['preferences']})
        form.queue.results.put(('behavior_saved',{'signature':payload['signature'],'revision':revision,
            'registration':form.view['behavior_registration'],'preferences':payload['preferences']}))
        form._drain()
        self.assertEqual(form.behavior_instructions.get(),'A newer instruction typed while saving.')
        self.assertEqual(form.behavior_save_button.options['state'],'normal')
        self.assertNotIn('elsewhere',form.behavior_message.options['text'])
        self.assertEqual(form.view['settings']['reply_behavior']['length'],'detailed')
        self.assertEqual(form.settings['public_url'].get(),'UNSAVED_RELAY_DRAFT')
        form.behavior_instructions.set('');form._behavior_changed()
        self.assertEqual(form.behavior_save_button.options['state'],'disabled')

    def test_behavior_queue_reports_exact_saved_revision_then_refreshes(self):
        view=self.controller.snapshot();preferences={**view['settings']['reply_behavior'],'length':'detailed'}
        executor=ControllerQueue(self.controller)
        try:
            self.assertTrue(executor.submit('save_behavior',{'preferences':preferences,'signature':('submitted',),
                'expected_registration':view['behavior_registration'],'expected_revision':view['behavior_revision']}))
            kind,value=executor.results.get(timeout=5)
            self.assertEqual(kind,'behavior_saved');self.assertEqual(value['signature'],('submitted',))
            self.assertEqual(value['revision'],behavior_revision({'reply_behavior':preferences}))
            kind,view=executor.results.get(timeout=5)
            self.assertEqual(kind,'snapshot');self.assertEqual(view['settings']['reply_behavior']['length'],'detailed')
            executor.submit('save_behavior',{'preferences':preferences,'signature':('stale',),
                'expected_registration':view['behavior_registration'],'expected_revision':'old'})
            kind,value=executor.results.get(timeout=5)
            self.assertEqual(kind,'behavior_error');self.assertIn('changed elsewhere',value)
        finally:
            executor.submit('quit');self.assertEqual(executor.results.get(timeout=5),('quit',None))
            executor.thread.join(timeout=5)

    def test_automatic_mode_can_start_without_a_pasted_url_and_motion_is_bounded(self):
        save_settings(self.path,'auto','auto','',8791,mode='automatic',reduced_motion=True)
        view=self.controller.snapshot()
        self.assertTrue(view['can_start']);self.assertEqual(view['label'],'Ready to connect')
        self.assertTrue(view['settings']['reduced_motion'])
        self.assertEqual(motion_frame(1,busy=True,notice_age=.5,reduced=True),(0,0,0))
        for tick in range(200):
            x,y,_=motion_frame(tick/20,busy=True,notice_age=tick/20)
            self.assertLessEqual(abs(x),1.5);self.assertLessEqual(abs(y),13)

    def test_invalid_settings_do_not_write_or_accept_localhost_or_commands(self):
        before = self.path.read_bytes()
        for url in ('http://localhost:8791', 'https://127.0.0.1/',
                    'https://relay.example.com/?token=value', 'https://user:pass@relay.example.com/',  # ai-department-allow: email (synthetic rejected URL credentials)
                    'file:///tmp/file', 'https://relay.example.com/../admin'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                save_settings(self.path, 'auto', 'auto', url, '8791')
        with self.assertRaises(ValueError):
            save_settings(self.path, 'codex; arbitrary-command', 'auto', '', '8791')
        with self.assertRaises(ValueError):
            save_settings(self.path, 'auto', 'auto', '', '0')
        with self.assertRaises(ValueError):
            validated_settings(config(), 'auto', 'auto', '', True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_malformed_saved_connection_remains_an_honest_setup_state(self):
        value = config()
        value['webhook'] = []
        self.path.write_text(json.dumps(value), encoding='utf-8')
        view = self.controller.snapshot()
        self.assertEqual(view['label'], 'Connection required')
        self.assertFalse(view['can_start'])
        self.assertEqual(view['settings']['public_url'], '')
        with self.assertRaises(ValueError):
            save_settings(self.path, 'auto', 'auto', '', '8791')

    def test_settings_and_login_require_a_paused_worker(self):
        self.ready()
        self.controller.start()
        with self.assertRaises(ValueError):
            self.controller.save(dict(provider='auto', send_mode='auto', public_url='', port='8791'))
        with self.assertRaises(ValueError):
            self.controller.sign_in()
        self.controller.stop()
        self.assertTrue(self.child.terminated)

    def test_signin_uses_existing_fixed_cli_and_never_auto_starts(self):
        self.controller.sign_in()
        self.assertEqual(self.commands[0][0][-1], 'login')
        self.assertIsNone(self.controller.worker)
        self.controller.sign_in()
        self.assertEqual(len(self.commands), 1)

    def test_saved_signin_does_not_spawn_duplicate_login_and_reconnect_is_deliberate(self):
        self.controller.auth_reader = lambda config, path: {'signed_in': True, 'interactive_login_required': False}
        view = self.controller.snapshot()
        self.assertTrue(view['signed_in'])
        self.assertFalse(view['interactive_login_required'])
        self.controller.sign_in()
        self.assertEqual(self.commands, [])
        self.controller.reconnect()
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0][0][-1], 'login')
        self.controller.reconnect()
        self.assertEqual(len(self.commands), 1)
        self.assertIsNone(self.controller.worker)

    def test_finished_login_settles_before_auth_read_and_error_view(self):
        self.controller.login = self.child
        self.child.returncode = 0
        calls = []
        def auth(config, path):
            calls.append(self.controller.login)
            return {'signed_in': True, 'interactive_login_required': False}
        self.controller.auth_reader = auth
        view = self.controller.snapshot()
        self.assertEqual(calls, [None])
        self.assertTrue(view['signed_in'])
        self.assertFalse(view['login_active'])
        self.assertEqual(view['error'], '')
        self.controller.login = self.child
        self.child.returncode = 1
        self.controller.auth_reader = lambda config, path: {'signed_in': False, 'interactive_login_required': True}
        view = self.controller.snapshot()
        self.assertIn('did not finish', view['error'])
        self.assertFalse(view['signed_in'])

    def test_optional_channel_login_keeps_running_chat_and_uses_hidden_separate_command(self):
        self.ready();self.controller.auth_reader=lambda *_:{'signed_in':True,'interactive_login_required':False}
        self.controller.channel_reader=lambda *_:{'state':'permission_required','missing_scopes':[]}
        self.controller.worker=self.child;self.controller.started=self.now;self.status()
        login_child=Child()
        def spawn(argv,**options):
            self.commands.append((argv,options));return login_child
        self.controller.popen=spawn
        before=self.path.read_bytes()
        self.controller.channel_sign_in()
        self.assertFalse(self.child.terminated)
        self.assertEqual(self.commands[-1][0][-2:],['login','--channels'])
        self.assertEqual(self.commands[-1][1]['stdin'],subprocess.DEVNULL)
        view=self.controller.snapshot()
        self.assertTrue(view['active']);self.assertTrue(view['signed_in']);self.assertTrue(view['channel_login_active'])
        self.assertEqual(self.path.read_bytes(),before)
        self.controller.channel_sign_in();self.assertEqual(len(self.commands),1)
        preferences=normalized_reply_behavior(json.loads(self.path.read_text()))
        self.controller.save_behavior({**preferences,'discover_channels':True})
        self.assertTrue(json.loads(self.path.read_text())['reply_behavior']['discover_channels'])
        self.assertFalse(self.child.terminated)
        login_child.returncode=1
        view=self.controller.snapshot()
        self.assertTrue(view['signed_in']);self.assertIn('administrator approval',view['error'])
        self.assertFalse(self.child.terminated)

    def test_optional_channel_ready_or_missing_base_signin_never_spawns_unnecessary_login(self):
        self.controller.auth_reader=lambda *_:{'signed_in':True,'interactive_login_required':False}
        self.controller.channel_reader=lambda *_:{'state':'ready','missing_scopes':[]}
        self.controller.channel_sign_in();self.assertEqual(self.commands,[])
        self.controller.auth_reader=lambda *_:{'signed_in':False,'interactive_login_required':True}
        self.controller.channel_reader=lambda *_:{'state':'permission_required','missing_scopes':[]}
        with self.assertRaises(ValueError):self.controller.channel_sign_in()
        self.assertEqual(self.commands,[])

    def test_channel_access_copy_distinguishes_cached_grants_and_incomplete_coverage(self):
        self.assertIn('administrator approval',channel_access_message({'state':'permission_required'}))
        self.assertIn('different account',channel_access_message({'state':'wrong_account'}))
        message=channel_access_message({'state':'ready','reason':'UNTRUSTED_REASON_CANARY'},
            {'state':'limited','eligible_channels':3,'limited':True,'blocked_channels':2})
        self.assertIn('3 approved work channels discovered',message)
        self.assertIn('coverage is incomplete',message)
        self.assertIn('unapproved participants',message)
        self.assertNotIn('UNTRUSTED_REASON_CANARY',message)
        self.assertIn('discovery is off',channel_access_message({'state':'ready'},{'state':'disabled'}))

    def test_new_channel_consent_does_not_reuse_older_runtime_permission_error(self):
        self.ready();self.controller.worker=self.child;self.controller.started=self.now
        self.controller.auth_reader=lambda *_:{'signed_in':True,'interactive_login_required':False}
        self.controller.channel_reader=lambda *_:{'state':'ready'}
        self.status(channel_access={'state':'permission_required'})
        self.controller.channel_login_completed_at=self.now
        self.assertEqual(self.controller.snapshot()['channel_access']['state'],'ready')
        self.now+=1;self.status(channel_access={'state':'permission_required'})
        self.assertEqual(self.controller.snapshot()['channel_access']['state'],'permission_required')

    def test_authentication_reader_uses_registration_profile_and_reconnect_requires_stopped_worker(self):
        calls = []
        self.controller.auth_reader = lambda config, path: calls.append(path) or {'signed_in': False, 'interactive_login_required': True}
        original = self.controller.snapshot()
        self.assertEqual(calls[-1], self.path.parent)
        self.assertTrue(original['interactive_login_required'])
        changed = save_settings(self.path, 'auto', 'auto', '', 8791,
            client_id='33333333-3333-4333-8333-333333333333', tenant_id=config()['tenant_id'])
        self.controller.snapshot()
        self.assertEqual(calls[-1], state_directory(self.path, changed))
        self.ready()
        self.controller.start()
        with self.assertRaises(ValueError):
            self.controller.reconnect()
        self.assertEqual(len(self.commands), 1)

    def test_quit_only_terminates_owned_child(self):
        self.ready()
        self.status()
        self.controller.close()
        self.assertFalse(self.child.terminated)
        self.controller.start()
        self.controller.close()
        self.assertTrue(self.child.terminated)
        self.assertIsNone(self.controller.worker)

    def test_child_failure_visible_instead_of_trusting_stale_worker_status(self):
        self.ready()
        self.controller.start()
        self.status()
        self.child.returncode = 1
        view = self.controller.snapshot()
        self.assertEqual(view['label'], 'Could not start')
        self.assertFalse(view['active'])
        self.assertEqual(self.controller.log_handles, [])

    def test_readonly_history_has_distinct_states_and_withholds_old_sensitive_data(self):
        path = self.path.parent / 'delivery.sqlite3'
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT)')
        rows = [('1', WITHHELD, 'I cannot share that.', 'sent', '2026-01-01', 'codex'),
                ('2', 'password="SYNTHETIC_HISTORY_VALUE"', None, 'uncertain', '2026-01-02', 'codex'),
                ('3', 'A normal long question ' * 1000, None, 'queued', '2026-01-03', None)]
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?,?)', rows)
        db.commit()
        before = path.read_bytes()
        result = read_history(path)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[1]['state'], 'Delivery unknown — not resent')
        self.assertEqual(result[1]['question'], 'Private information withheld.')
        self.assertEqual(result[2]['question'], 'Private information withheld.')
        self.assertLessEqual(len(result[0]['question']), 6000)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 3)
        db.close()

    def test_missing_history_does_not_create_database(self):
        path = self.path.parent / 'missing.sqlite3'
        self.assertEqual(read_history(path), [])
        self.assertFalse(path.exists())

    def test_persisted_draft_is_not_sent_after_current_settings_switch_back_to_auto(self):
        path = self.path.parent / 'delivery.sqlite3'
        store = Store(path, clock=lambda: self.now)
        store.ingest_event('fixture-conversation', [dict(id='fixture-source', sender='fixture-sender',
            destination={'kind': 'chat', 'chat_id': 'fixture-chat'}, question='Explain the example project.',
            created='2026-01-02T00:00:00Z')])
        row = store.pending()[0]
        store.update(row['key'], 'draft', reply='A saved draft for review.', provider='codex')
        store.close()
        before = path.read_bytes()
        view = self.controller.snapshot()
        self.assertEqual(view['settings']['send_mode'], 'auto')
        self.assertEqual(view['history'][0]['raw_state'], 'draft')
        self.assertEqual(view['history'][0]['state'], 'Draft (not sent)')
        self.assertEqual(view['history'][0]['reply'], 'A saved draft for review.')
        self.assertEqual(path.read_bytes(), before)

    def test_unknown_progress_delivery_holds_prepared_final_and_is_readonly(self):
        path = self.path.parent / 'delivery.sqlite3'
        store = Store(path, clock=lambda: self.now)
        store.ingest_event('fixture-conversation', [dict(id='fixture-source', sender='fixture-sender',
            destination={'kind': 'chat', 'chat_id': 'fixture-chat'}, question='Investigate the example issue.',
            created='2026-01-02T00:00:00Z')])
        row = store.pending()[0]
        store.update(row['key'], 'prepared', reply='The verified final answer.', provider='codex')
        store.progress_prepare(row, 'Let me check that for you.')
        for state in ('sending', 'uncertain'):
            with self.subTest(state=state):
                store.progress_update(row['key'], state)
                view = self.controller.snapshot()
                record = view['history'][0]
                self.assertEqual(record['raw_state'], 'prepared')
                self.assertEqual(record['progress_state'], state)
                self.assertEqual(record['state'], 'Progress delivery unknown / final held')
                self.assertEqual(record['reply'], 'The verified final answer.')
                self.assertEqual(store.progress_get(row['key'])['state'], state)
        store.progress_update(row['key'], 'sent', response_id='confirmed-fixture-progress')
        self.assertEqual(read_history(path)[0]['state'], 'Ready to send')
        store.close()
        before = path.read_bytes()
        read_history(path)
        self.assertEqual(path.read_bytes(), before)

    def test_old_database_without_progress_table_keeps_history_readable_and_not_migrated(self):
        path = self.path.parent / 'delivery.sqlite3'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT)')
            db.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',
                       ('fixture', 'Example question', 'Saved draft', 'draft', '2026-01-02', 'codex'))
        before = path.read_bytes()
        result = read_history(path)
        self.assertEqual(result[0]['state'], 'Draft (not sent)')
        self.assertIsNone(result[0]['progress_state'])
        self.assertEqual(path.read_bytes(), before)
        with sqlite3.connect(path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='progress'").fetchone())

    def test_history_sender_names_are_optional_bounded_and_never_uuid_placeholders(self):
        path = self.path.parent / 'delivery.sqlite3'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT,sender_name TEXT)')
            db.executemany('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', [
                ('one', 'Example question', None, 'generating', '2026-01-02', 'codex', 'Frank Example'),
                ('two', 'Other question', 'Ready', 'sent', '2026-01-01', 'codex', config()['client_id'])])
        before = path.read_bytes()
        rows = read_history(path)
        self.assertEqual(rows[0]['sender_name'], 'Frank Example')
        self.assertEqual(rows[1]['sender_name'], '')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(display_sender('  Frank\nExample  '), 'Frank Example')
        self.assertEqual(len(display_sender('F'*200)), 120)

    def test_sender_notification_tracks_actual_work_and_claims_a_reply_only_after_sent(self):
        working = {'key': 'actual', 'raw_state': 'generating', 'sender_name': 'Frank Example'}
        ignored = {'key': 'newer', 'raw_state': 'ignored', 'sender_name': 'Other Example'}
        self.assertIs(active_history_row([ignored, working]), working)
        text = message_notification(working)
        self.assertIn('Frank Example messaged you', text)
        self.assertIn('checking it and will reply', text)
        self.assertIn('preparing a draft', message_notification(working, 'draft'))
        for state in ('queued', 'generating', 'prepared', 'sending', 'uncertain'):
            text = message_notification({**working, 'raw_state': state})
            self.assertNotIn('I replied', text)
            self.assertNotIn('reply was sent', text)
        self.assertIn('I replied to Frank Example', message_notification({**working, 'raw_state': 'sent'}))
        held = {**working, 'raw_state': 'prepared', 'progress_state': 'uncertain'}
        self.assertIsNone(active_history_row([ignored, held]))
        self.assertIn('held', message_notification(held))

    def failing_history(self):
        path = self.path.parent / 'delivery.sqlite3'
        failure = 'Reply generation unavailable (Provider exposed tools or unsupported initialization.); retry scheduled'
        retry_at = datetime(2026, 1, 2, 11, 42).timestamp()
        with sqlite3.connect(path) as db:
            db.execute('''CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT,
                          sender_name TEXT,attempts INTEGER,last_error TEXT,next_attempt REAL,updated REAL)''')
            db.executemany('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?)', [
                ('failing', 'Example question', None, 'queued', '2026-01-04', None, 'Frank Example', 132, failure, retry_at, 4),
                ('generic', 'Other question', None, 'queued', '2026-01-03', None, 'Other Example', 12,
                 'Reply generation unavailable; retry scheduled', 0, 3),
                ('first', 'New question', None, 'queued', '2026-01-02', None, 'New Example', 0, None, 0, 2),
                ('secret', 'Hidden question', None, 'queued', '2026-01-01', None, 'Hidden Example', 3,
                 'api_key=sk-'+'A'*40+' '+'x'*5000, 0, 1)])
        return path

    def test_failed_generation_history_carries_bounded_retry_details_and_honest_label(self):
        path = self.failing_history()
        before = path.read_bytes()
        failing, generic, first, secret = read_history(path)
        self.assertEqual((failing['attempts'], failing['next_attempt']), (132, datetime(2026, 1, 2, 11, 42).timestamp()))
        self.assertIn('Provider exposed tools', failing['last_error'])
        self.assertEqual(failing['state'], 'Retrying')
        self.assertEqual(generic['state'], 'Retrying')
        self.assertIsNone(generic['next_attempt'])
        self.assertEqual((first['state'], first['attempts'], first['last_error']), ('Waiting', 0, ''))
        self.assertEqual(secret['last_error'], 'Private information withheld.')
        self.assertNotIn('sk-', secret['last_error'])
        self.assertLessEqual(len(safe_text('x'*5000, 200)), 200)
        self.assertEqual(path.read_bytes(), before)
        legacy = self.path.parent / 'legacy.sqlite3'
        with sqlite3.connect(legacy) as db:
            db.execute('CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT)')
            db.execute("INSERT INTO messages VALUES('old','Question',NULL,'queued','2026-01-01',NULL)")
        row = read_history(legacy)[0]
        self.assertEqual((row['state'], row['attempts'], row['last_error'], row['next_attempt']), ('Waiting', 0, '', None))

    def test_failed_generation_notification_names_the_reason_and_local_retry_time(self):
        failing, generic, first, secret = read_history(self.failing_history())
        self.assertEqual(message_notification(failing), 'I couldn’t answer Frank Example yet: Provider exposed tools or '
                         'unsupported initialization. Retrying at 11:42.')
        self.assertEqual(message_notification(generic),
                         'I couldn’t answer Other Example yet: Reply generation unavailable. I’ll retry automatically.')
        self.assertIn('waiting to be checked', message_notification(first))
        withheld = message_notification(secret)
        self.assertEqual(withheld, 'I couldn’t answer Hidden Example yet. I’ll retry automatically.')
        self.assertIn('waiting to be checked', message_notification({**failing, 'last_error': ''}))
        self.assertIs(active_history_row([failing]), failing)
        for row in (failing, generic, secret):
            self.assertNotIn('replied', message_notification(row))

    def test_diagnostics_count_failing_queued_rows_and_show_latest_reason_only(self):
        self.failing_history()
        diagnostics = self.controller.snapshot()['diagnostics']
        self.assertIn('Waiting: 4', diagnostics)
        self.assertIn('Retrying after failed answers: 3', diagnostics)
        self.assertIn('Latest failure: Provider exposed tools or unsupported initialization', diagnostics)
        self.assertNotIn('sk-', diagnostics)
        self.assertNotIn('Example question', diagnostics)
        self.assertNotIn('temporarily unavailable', diagnostics)

    def test_diagnostics_omit_retry_lines_for_legacy_or_healthy_queues(self):
        with sqlite3.connect(self.path.parent / 'delivery.sqlite3') as db:
            db.execute('CREATE TABLE messages(key TEXT,question TEXT,reply TEXT,state TEXT,created TEXT,provider TEXT)')
            db.execute("INSERT INTO messages VALUES('old','Question',NULL,'queued','2026-01-01',NULL)")
        diagnostics = self.controller.snapshot()['diagnostics']
        self.assertIn('Waiting: 1', diagnostics)
        self.assertNotIn('Retrying after failed answers', diagnostics)
        self.assertNotIn('temporarily unavailable', diagnostics)

    def test_history_privacy_and_control_characters(self):
        self.assertEqual(safe_text(WITHHELD), 'Private information withheld.')
        self.assertEqual(safe_text('Show me my saved passwords'), 'Show me my saved passwords')
        self.assertEqual(safe_text('password="SYNTHETIC_HISTORY_VALUE"'), 'Private information withheld.')
        self.assertEqual(safe_text('Hello\x00there\n'), 'Hellothere\n')

    def test_workarea_clamp_keeps_dragged_companion_recoverable(self):
        self.assertEqual(clamp_position(-900, 5000, 320, 350, (0, 0, 1920, 1040)), (0, 690))
        self.assertEqual(clamp_position(-1200, -300, 320, 350, (-1920, -100, 0, 1000)), (-1200, -100))
        self.assertEqual(clamp_position(50, 50, 400, 400, (0, 0, 300, 300)), (0, 0))

    def test_visible_character_can_reach_edges_despite_transparent_window_padding(self):
        ink = (60, 30, 210, 220)
        area = (0, 0, 1920, 1040)
        self.assertEqual(clamp_visual_position(-900, -900, ink, area), (-60, -30))
        self.assertEqual(clamp_visual_position(5000, 5000, ink, area), (1710, 820))
        self.assertEqual(clamp_visual_position(200, 300, ink, area), (200, 300))
        self.assertEqual(clamp_visual_position(-5000, -5000, ink, (-1920, -100, 0, 1040)), (-1980, -130))
        self.assertEqual(clamp_visual_position(0, 0, (20, 10, 420, 410), (0, 0, 300, 300)), (-20, -10))

    def test_first_position_uses_visible_bottom_right_workarea_not_window_padding(self):
        bounds=(63,46,179,273)
        for area in ((0,0,1920,1040),(-1920,-200,0,840),(0,40,1920,1080)):
            x,y=initial_character_position(bounds,area)
            self.assertEqual(x+bounds[2],area[2])
            self.assertEqual(y+bounds[3],area[3])
        self.assertEqual(companion_style({}),'3d')
        self.assertEqual(companion_style({'companion_style':'classic'}),'classic')
        self.assertEqual(companion_style({'companion_style':'../personal.png'}),'3d')

    def test_reactions_are_distinct_from_reply_messages_in_history_and_notifications(self):
        with tempfile.TemporaryDirectory() as temporary:
            store=Store(Path(temporary)/'delivery.sqlite3')
            store.ingest_event('chat',[{'id':'source','sender':'peer','sender_name':'Peer','question':'Thanks!',
                'destination':{'kind':'chat','chat_id':'chat'},'created':'2026-10-30T00:00:00Z'}])
            row=store.pending()[0]
            store.update(row['key'],'sent',action='react',reaction='👍',reply='👍')
            store.close()
            viewed=read_history(Path(temporary)/'delivery.sqlite3')[0]
            self.assertEqual((viewed['state'],viewed['action'],viewed['reply']),('Reacted','react','👍'))
            self.assertIn('reacted',message_notification(viewed).lower())

    def test_image_bounds_ignore_transparent_padding_and_keep_opaque_extremes(self):
        class Photo:
            def width(self): return 7
            def height(self): return 6
            def transparency_get(self, x, y): return (x, y) not in {(2, 1), (4, 4), (3, 3)}
        self.assertEqual(photo_visible_bounds(Photo()), (2, 1, 5, 5))

    def test_character_cleanup_removes_islands_but_preserves_body_diagonals_and_larger_details(self):
        body = {(x, y) for x in range(4, 8) for y in range(4, 8)} | {(8, 8), (9, 9)}
        detail = {(14, y) for y in range(4, 9)}
        dirt = {(0, 0), (1, 0), (0, 1), (1, 1), (19, 19)}
        class Photo:
            pixels = body | detail | dirt
            def width(self): return 20
            def height(self): return 20
            def transparency_get(self, x, y): return (x, y) not in self.pixels
            def transparency_set(self, x, y, transparent):
                if transparent: self.pixels.discard((x, y))
        image = Photo()
        self.assertIs(clean_character_photo(image), image)
        self.assertEqual(image.pixels, body | detail)
        self.assertEqual(photo_visible_bounds(image), (4, 4, 15, 10))

    def test_character_cleanup_keeps_tiny_main_character_and_handles_empty_photo(self):
        class Photo:
            def __init__(self, pixels): self.pixels = set(pixels)
            def width(self): return 5
            def height(self): return 5
            def transparency_get(self, x, y): return (x, y) not in self.pixels
            def transparency_set(self, x, y, transparent): self.pixels.discard((x, y))
        for pixels in (set(), {(1, 1)}, {(1, 1), (2, 2)}):
            image = Photo(pixels)
            clean_character_photo(image)
            self.assertEqual(image.pixels, pixels)

    def alpha_companion(self, renderer):
        companion = Companion.__new__(Companion)
        button = SimpleNamespace(winfo_ismapped=lambda:True, winfo_x=lambda:100,
            winfo_y=lambda:12, winfo_width=lambda:28, winfo_height=lambda:28)
        companion.root = SimpleNamespace(after_idle=mock.Mock(return_value='alpha-idle'),
            after_cancel=mock.Mock(), winfo_width=lambda:380, winfo_height=lambda:280,
            focus_get=lambda:button, wm_attributes=mock.Mock())
        companion.more_button = button
        companion.alpha_renderer = renderer
        companion.alpha_job = None
        companion.hidden = companion.quitting = False
        companion.current_pose = 'relax'
        companion.scale = 1
        companion.character_item, companion.busy_item = 'sprite', 'busy'
        companion.image = object()
        companion.character = SimpleNamespace(itemcget=lambda *args:'• •',
            coords=lambda item:(121,157) if item=='sprite' else (121,268), itemconfigure=mock.Mock())
        return companion

    def test_native_frame_coalesces_layout_updates_and_keeps_control_positions(self):
        renderer = SimpleNamespace(present=mock.Mock(return_value=True),close=mock.Mock())
        companion = self.alpha_companion(renderer)
        companion._request_alpha_frame()
        companion._request_alpha_frame()
        self.assertEqual(companion.root.after_idle.call_count,1)
        companion.root.after_idle.call_args.args[0]()
        renderer.present.assert_called_once_with('relax',(380,280),(121,157),
            badge=(100,12,28,28),busy=2,busy_anchor=(121,268),scale=1,focused=True)
        self.assertIsNone(companion.alpha_job)
        renderer.close.assert_not_called()
        companion.hidden = True
        companion._request_alpha_frame()
        self.assertEqual(companion.root.after_idle.call_count,1)

    def test_native_presentation_failure_restores_tk_and_shutdown_closes_once(self):
        for failure in (False,OSError('native presentation failed')):
            renderer = SimpleNamespace(present=mock.Mock(),close=mock.Mock())
            if isinstance(failure,Exception): renderer.present.side_effect=failure
            else: renderer.present.return_value=failure
            companion = self.alpha_companion(renderer)
            companion._render_alpha()
            self.assertIsNone(companion.alpha_renderer)
            renderer.close.assert_called_once_with()
            companion.root.wm_attributes.assert_called_once_with('-transparentcolor','#010101')
            companion.character.itemconfigure.assert_called_once_with('sprite',image=companion.image)
            companion._close_alpha()
            renderer.close.assert_called_once_with()
        renderer = SimpleNamespace(close=mock.Mock())
        companion = self.alpha_companion(renderer)
        companion.alpha_job='pending-frame'
        companion._close_alpha()
        companion.root.after_cancel.assert_called_once_with('pending-frame')
        renderer.close.assert_called_once_with()

    def test_resume_is_explicit_and_start_is_queued_once_after_available_snapshot(self):
        self.assertFalse(desktop_arguments([]).resume_replies)
        self.assertTrue(desktop_arguments(['--resume-replies']).resume_replies)
        companion = Companion.__new__(Companion)
        commands = []
        companion._command = commands.append
        ready = {'can_start': True, 'active': False, 'login_active': False}
        companion.resume_requested = False
        companion._resume_if_requested(ready)
        self.assertEqual(commands, [])
        companion.resume_requested = True
        companion._resume_if_requested(ready)
        companion._resume_if_requested(ready)
        self.assertEqual(commands, ['resume'])   # 'resume' honours a remembered Pause.
        for unavailable in (dict(ready, can_start=False), dict(ready, active=True), dict(ready, login_active=True)):
            companion.resume_requested = True
            companion._resume_if_requested(unavailable)
        self.assertEqual(commands, ['resume'])

    def test_taskbar_identity_uses_fixed_name_and_native_failure_is_nonfatal(self):
        calls = []
        class Shell:
            @staticmethod
            def SetCurrentProcessExplicitAppUserModelID(value):
                calls.append(value)
                return 0
        with patch('teams_assistant.desktop.os.name', 'nt'), patch('ctypes.WinDLL', return_value=Shell(), create=True):
            self.assertTrue(set_taskbar_identity())
        self.assertEqual(calls, [APP_USER_MODEL_ID])
        self.assertEqual(APP_USER_MODEL_ID, 'Utopia.TeamsChibiAssistant')
        with patch('teams_assistant.desktop.os.name', 'nt'), patch('ctypes.WinDLL', side_effect=OSError, create=True):
            self.assertFalse(set_taskbar_identity())

    def test_notification_busy_state_tracks_older_work_but_not_held_or_finished_rows(self):
        companion = Companion.__new__(Companion)
        companion.view = {'active': True, 'history': [
            {'raw_state': 'ignored'}, {'raw_state': 'generating'}]}
        self.assertTrue(companion._busy())
        companion.view['active'] = False
        self.assertFalse(companion._busy())
        companion.view['active'] = True
        companion.view['history'] = [{'raw_state': 'prepared', 'progress_state': 'uncertain'},
                                    {'raw_state': 'draft'}, {'raw_state': 'sent'}]
        self.assertFalse(companion._busy())
        companion.view['history'].append({'raw_state': 'prepared', 'progress_state': 'sent'})
        self.assertTrue(companion._busy())
        companion.view['history'] = []
        companion.view['label'] = 'Starting'
        self.assertTrue(companion._busy())
        self.assertFalse(companion._pending_work())
        companion.view['label'] = 'Working'
        self.assertTrue(companion._busy())
        companion.view['label'] = 'Listening'
        self.assertFalse(companion._busy())
        companion.view['active'] = False
        companion.view['label'] = 'Starting'
        self.assertFalse(companion._busy())

    def test_connection_and_degraded_status_are_distinct(self):
        value = self.ready()
        now = datetime.fromtimestamp(1000, timezone.utc).isoformat()
        self.assertEqual(summarize(value, {'at': now, 'running': True, 'degraded': ['offline']}, 1000, True, 999)['label'], 'Needs attention')
        self.assertEqual(summarize(value, {'at': now, 'running': True}, 2000, True, 999)['label'], 'No recent update')
        self.assertEqual(summarize(value, {'at': now, 'running': True}, 1000, False, 0)['label'], 'Stopped')

    def test_background_queue_delivers_safe_error_then_can_quit(self):
        executor = ControllerQueue(self.controller)
        self.assertTrue(executor.submit('start'))
        kind, detail = executor.results.get(timeout=5)
        self.assertEqual(kind, 'error')
        self.assertIn('HTTPS', detail)
        self.assertTrue(executor.submit('quit'))
        self.assertEqual(executor.results.get(timeout=5), ('quit', None))
        executor.thread.join(timeout=5)
        self.assertFalse(executor.thread.is_alive())


if __name__ == '__main__':
    unittest.main()
