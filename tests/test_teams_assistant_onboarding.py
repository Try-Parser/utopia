"""First-run validation and safe provisional saves; no sign-in or GUI required."""
import json
import queue
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.onboarding import SetupWizard,needs_setup,validated_setup,save_setup,companion_style
from teams_assistant.profiles import registration_key,state_directory
from teams_assistant.state import InstanceLock,StateError


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.scratch=tempfile.TemporaryDirectory();self.addCleanup(self.scratch.cleanup)
        self.root=Path(self.scratch.name);self.project=self.root/'project';self.project.mkdir()
        self.path=self.root/'state/config.json'
        self.values={'client_id':'11111111-1111-4111-8111-111111111111',
            'tenant_id':'22222222-2222-4222-8222-222222222222','display_name':'Example Engineer',
            'role':'Senior software engineer','companion_style':'classic','folders':[str(self.project)],
            'length':'detailed','image_analysis':True,'reactions':True,'selective_replies':True}

    def test_only_missing_invalid_or_interrupted_new_setup_requires_wizard(self):
        self.assertTrue(needs_setup({}))
        self.assertFalse(needs_setup(self.values))
        self.assertTrue(needs_setup({**self.values,'client_id':'bad'}))
        self.assertTrue(needs_setup({**self.values,'tenant_id':'00000000-0000-0000-0000-000000000000'}))
        self.assertTrue(needs_setup({**self.values,'setup_in_progress':True}))
        self.assertEqual(companion_style({}),'3d')
        with self.assertRaises(ValueError):companion_style({'companion_style':'other'})

    def test_new_setup_is_complete_only_after_explicit_finish(self):
        provisional=save_setup(self.path,self.values,complete=False)
        self.assertTrue(needs_setup(provisional))
        self.assertFalse(provisional['setup_complete'])
        complete=save_setup(self.path,self.values)
        self.assertFalse(needs_setup(complete))
        self.assertNotIn('setup_in_progress',complete)
        self.assertEqual(complete['provider'],'auto')
        self.assertEqual(complete['repositories'][0]['root'],str(self.project.resolve()))
        self.assertEqual(complete['reply_behavior']['display_name'],'Example Engineer')
        self.assertEqual(complete['companion_style'],'classic')

    def test_preserves_unknown_connector_and_identity_isolation_fields(self):
        original=save_setup(self.path,self.values)
        original.update(unknown={'keep':True},datadog={'configured':'retained'},
            atlassian={'base_url':'https://example.atlassian.net','spaces':['ENG']})
        self.path.write_text(json.dumps(original),encoding='utf-8')
        saved=save_setup(self.path,{**self.values,'client_id':'33333333-3333-4333-8333-333333333333'})
        self.assertEqual(saved['unknown'],original['unknown'])
        self.assertEqual(saved['datadog'],original['datadog'])
        self.assertEqual(saved['atlassian'],original['atlassian'])
        self.assertEqual(saved['legacy_registration'],registration_key(original))
        self.assertNotEqual(state_directory(self.path,saved),self.path.parent)

    def test_invalid_fields_and_active_worker_never_change_configuration(self):
        original=save_setup(self.path,self.values);before=self.path.read_bytes()
        for changes in ({'display_name':''},{'client_id':'bad'},{'folders':[]},{'image_analysis':'yes'},
                        {'folders':['relative']},{'atlassian_site':'https://wrong.example/path'},
                        {'atlassian_site':'https://example.atlassian.net','atlassian_env':str(self.root/'missing.env')}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):save_setup(self.path,{**self.values,**changes})
            self.assertEqual(self.path.read_bytes(),before)
        with InstanceLock(self.path.parent/'worker.lock'):
            with self.assertRaises(StateError):save_setup(self.path,self.values)
        self.assertEqual(self.path.read_bytes(),before)

    def test_malformed_existing_config_is_not_overwritten(self):
        self.path.parent.mkdir();self.path.write_text('{broken',encoding='utf-8')
        before=self.path.read_bytes()
        with self.assertRaises(ValueError):save_setup(self.path,self.values)
        self.assertEqual(self.path.read_bytes(),before)

    def test_local_project_symlink_is_rejected(self):
        link=self.root/'link'
        try:link.symlink_to(self.project,target_is_directory=True)
        except OSError:self.skipTest('Symlinks unavailable')
        with self.assertRaises(ValueError):validated_setup({}, {**self.values,'folders':[str(link)]})

    def test_delayed_status_after_back_does_not_touch_destroyed_widgets_or_stop_polling(self):
        class Widget:
            destroyed=False
            def configure(self,**values):
                if self.destroyed:raise AssertionError('Updated a destroyed sign-in widget')
        class Root:
            scheduled=[]
            def after(self,delay,callback):self.scheduled.append(callback)
        class Variable:
            def set(self,value):self.value=value
        wizard=SetupWizard.__new__(SetupWizard)
        wizard.root=Root();wizard.step=3;wizard.step_generation=1
        wizard.busy=False;wizard.status_pending=False;wizard.closed=False;wizard.login_active=False
        wizard.jobs=queue.Queue();wizard.results=queue.Queue()
        wizard.back=Widget();wizard.next=Widget();wizard.note=Widget()
        wizard.signin=Widget();wizard.signin_note=Widget();wizard.provider_text=Variable()
        started=threading.Event();release=threading.Event();finished=threading.Event()
        def delayed_snapshot():
            started.set();release.wait(3)
            return {'signed_in':True,'login_active':False}
        def show_previous_step():
            wizard.step_generation+=1
            wizard.signin.destroyed=True;wizard.signin_note.destroyed=True
        wizard._show_step=show_previous_step
        worker=threading.Thread(target=lambda:(wizard._work(),finished.set()),daemon=True)
        worker.start()
        try:
            wizard._submit('status',delayed_snapshot)
            self.assertTrue(started.wait(2))
            wizard._back()
            self.assertEqual(wizard.step,2)
            release.set()
            result=wizard.results.get(timeout=2);wizard.results.put(result)
            wizard._poll()
            self.assertFalse(wizard.status_pending)
            self.assertTrue(wizard.root.scheduled)
            # A stale response is also rejected after returning to the sign-in page.
            wizard.step=3;wizard.step_generation+=1
            wizard.signin=Widget();wizard.signin_note=Widget()
            wizard.results.put(result)
            wizard.results.put(('providers',['Codex'],None,wizard.step_generation))
            wizard.controller=type('Controller',(),{'path':self.root/'not-saved.json'})()
            wizard._poll()
            self.assertIn('Codex',wizard.provider_text.value)
            self.assertEqual(len(wizard.root.scheduled),2)
        finally:
            release.set();wizard.close();self.assertTrue(finished.wait(2))
