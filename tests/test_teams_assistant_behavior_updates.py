"""Private atomic preferences and message-boundary application, without network."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.behavior_settings import behavior_revision,merge_behavior_settings
from teams_assistant.behavior_updates import BehaviorReloader,config_edit_lock,save_reply_behavior
from teams_assistant.profiles import registration_key
from teams_assistant.state import InstanceLock


class BehaviorUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'config.json'
        self.config={'client_id':'11111111-1111-4111-8111-111111111111',
                     'tenant_id':'22222222-2222-4222-8222-222222222222',
                     'provider':'codex','send_mode':'auto','webhook':{'mode':'automatic','port':8791},
                     'repositories':[{'root':self.temp.name,'name':'fixture'}],
                     'unknown':{'preserve':['one','two']},'reply_behavior':{'length':'short'}}
        self.write(self.config)

    def write(self,config):self.path.write_text(json.dumps(config),encoding='utf-8')

    def test_behavior_only_save_works_while_worker_lock_is_held_and_preserves_other_fields(self):
        with InstanceLock(self.path.parent/'worker.lock'):
            saved=save_reply_behavior(self.path,{'length':'detailed'},expected_registration=registration_key(self.config),
                                      expected_revision=behavior_revision(self.config))
        for key,value in self.config.items():
            if key!='reply_behavior':self.assertEqual(saved[key],value)
        self.assertEqual(saved['reply_behavior']['length'],'detailed')
        self.assertEqual(saved['reply_behavior_revision'],behavior_revision(saved))
        self.assertEqual(json.loads(self.path.read_text()),saved)
        self.assertEqual(list(self.path.parent.glob('*.tmp')),[])

    def test_expected_guards_use_actual_preferences_and_registration_not_stored_hash(self):
        self.config['reply_behavior_revision']='untrusted-stale-value';self.write(self.config)
        saved=save_reply_behavior(self.path,{'length':'balanced'},expected_revision=behavior_revision(self.config))
        before=self.path.read_bytes()
        for options in ({'expected_revision':behavior_revision(self.config)}, {'expected_registration':'wrong-registration'}):
            with self.assertRaises(ValueError):save_reply_behavior(self.path,{'length':'detailed'},**options)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(saved['reply_behavior']['length'],'balanced')

    def test_all_cooperating_writers_share_edit_lock_and_failed_replace_cleans_unique_temp(self):
        before=self.path.read_bytes()
        with config_edit_lock(self.path),self.assertRaisesRegex(ValueError,'saved elsewhere'):
            save_reply_behavior(self.path,{'length':'detailed'})
        with patch('teams_assistant.behavior_updates.os.replace',side_effect=OSError('synthetic disk failure')):
            with self.assertRaises(OSError):save_reply_behavior(self.path,{'length':'detailed'})
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(list(self.path.parent.glob('*.tmp')),[])

    def test_fresh_compare_prevents_overwriting_external_edits_during_atomic_write(self):
        original_sync=__import__('os').fsync
        changed={**self.config,'unknown':{'preserve':['external-edit']}}
        def alter_after_flush(descriptor):
            original_sync(descriptor);self.write(changed)
        with patch('teams_assistant.behavior_updates.os.fsync',side_effect=alter_after_flush),self.assertRaises(ValueError):
            save_reply_behavior(self.path,{'length':'detailed'})
        self.assertEqual(json.loads(self.path.read_text()),changed)
        self.assertEqual(list(self.path.parent.glob('*.tmp')),[])

    def test_invalid_partial_or_changed_identity_keeps_last_good_with_redacted_status(self):
        class Assistant:
            calls=[]
            def apply_reply_behavior(self,preferences,revision):self.calls.append((preferences,revision))
        assistant=Assistant();reload=BehaviorReloader(self.path,self.config)
        initial=reload.status()['applied_behavior_revision']
        for invalid in ('{"private":"SYNTHETIC_PRIVATE_VALUE",',
                        json.dumps({**self.config,'reply_behavior':{'length':'invalid'}}),
                        json.dumps({**self.config,'tenant_id':'33333333-3333-4333-8333-333333333333'})):
            self.path.write_text(invalid,encoding='utf-8')
            status=reload.refresh(assistant)
            self.assertEqual(status['applied_behavior_revision'],initial)
            self.assertTrue(status['behavior_reload_error'])
            self.assertNotIn('SYNTHETIC_PRIVATE_VALUE',json.dumps(status))
        self.assertEqual(assistant.calls,[])
        saved=merge_behavior_settings(self.config,{'length':'detailed'});self.write(saved)
        status=reload.refresh(assistant)
        self.assertEqual(status['applied_behavior_revision'],behavior_revision(saved))
        self.assertIsNone(status['behavior_reload_error'])
        self.assertEqual(len(assistant.calls),1)
        reload.refresh(assistant);self.assertEqual(len(assistant.calls),1)


if __name__=='__main__':unittest.main()
