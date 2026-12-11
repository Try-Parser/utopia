"""Private configuration checks; no account access or provider execution."""
import importlib.util
import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
import io
from unittest.mock import MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import teams_reply
from teams_assistant.profiles import registration_key, state_directory


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.path=self.root/'config.json'
        self.config={'client_id':'11111111-1111-4111-8111-111111111111',
                     'tenant_id':'22222222-2222-4222-8222-222222222222',
                     'send_mode':'auto','provider':'auto','repositories':[{'root':str(self.root),'name':'fixture'}]}

    def save(self):self.path.write_text(json.dumps(self.config),encoding='utf-8')

    def test_configuration_rejects_arbitrary_provider_and_short_poll(self):
        self.config['provider']='shell';self.save()
        with self.assertRaises(ValueError):teams_reply.load_config(self.path)
        self.config['provider']='auto';self.config['poll_seconds']=1;self.save()
        with self.assertRaises(ValueError):teams_reply.load_config(self.path)

    def test_configuration_binds_state_to_private_config_location(self):
        self.config['state_dir']='/untrusted/other';self.save()
        self.assertEqual(teams_reply.load_config(self.path)['state_dir'],str(self.root.resolve()))

    def test_configuration_rejects_unsafe_trusted_work_tenant_rules(self):
        self.config['trusted_work_tenants']=[{'tenant_id':'33333333-3333-4333-8333-333333333333','email_domains':['*.example']}]
        self.save()
        with self.assertRaises(ValueError):teams_reply.load_config(self.path)

    def test_project_discovery_is_bounded_and_excludes_private_agent_directories(self):
        for relative in ('web/.git','.claude/private/.git','worktrees/web/.git','node_modules/pkg/.git'):
            (self.root/relative).mkdir(parents=True)
        found=teams_reply.discover_repositories([self.root])
        self.assertEqual([item['name'] for item in found],['web'])

    def test_unconfigured_run_cannot_start_graph_or_poll(self):
        self.config['webhook']={'public_url':'','mode':'manual'}
        self.save()
        with patch.object(teams_reply,'protect_directory'), patch.object(teams_reply,'OAuthClient'), \
                patch.object(teams_reply,'GraphClient') as graph, patch.object(teams_reply,'WebhookRuntime') as runtime:
            self.assertEqual(teams_reply.main(['--config',str(self.path),'run','--once']),1)
        graph.assert_not_called();runtime.assert_not_called()
        self.assertFalse((self.root/'delivery.sqlite3').exists())

    def test_legacy_empty_callback_uses_automatic_mode_without_polling(self):
        self.save()
        assistant=MagicMock();assistant.errors={}
        runtime=MagicMock();runtime.status.return_value={'state':'running','error':None}
        with patch.object(teams_reply,'protect_directory'), patch.object(teams_reply,'OAuthClient'), \
                patch.object(teams_reply,'GraphClient'), patch.object(teams_reply,'Assistant',return_value=assistant), \
                patch.object(teams_reply,'WebhookRuntime') as runtime_type:
            runtime_type.return_value.__enter__.return_value=runtime
            self.assertEqual(teams_reply.main(['--config',str(self.path),'run','--once']),0)
        self.assertEqual(runtime_type.call_args.args[0]['webhook']['mode'],'automatic')
        runtime.step.assert_called_once();assistant.cycle.assert_not_called()

    def changed_registration(self):
        changed={**self.config,'legacy_registration':registration_key(self.config),
                 'client_id':'33333333-3333-4333-8333-333333333333'}
        self.path.write_text(json.dumps(changed),encoding='utf-8')
        return changed

    def test_login_rereads_registration_under_global_lock_and_uses_isolated_vault(self):
        self.save()
        original=self.root/'tokens.dpapi';original.write_bytes(b'fixture-root-token')
        locks=[]
        @contextmanager
        def change_when_locked(path):
            locks.append(path);self.changed_registration();yield
        with patch.object(teams_reply,'InstanceLock',side_effect=change_when_locked), \
                patch.object(teams_reply,'protect_directory') as protect, \
                patch.object(teams_reply,'OAuthClient') as oauth, patch.object(teams_reply,'TokenVault') as vault:
            self.assertEqual(teams_reply.main(['--config',str(self.path),'login']),0)
        expected=state_directory(self.path,json.loads(self.path.read_text()))
        self.assertEqual(locks,[self.root/'worker.lock'])
        vault.assert_called_once_with(expected/'tokens.dpapi')
        self.assertEqual(oauth.call_args.args[0]['client_id'],'33333333-3333-4333-8333-333333333333')
        protect.assert_any_call(expected);oauth.return_value.login.assert_called_once()
        self.assertEqual(original.read_bytes(),b'fixture-root-token')

    def test_run_rereads_config_under_global_lock_and_routes_all_state_together(self):
        self.save();locks=[]
        @contextmanager
        def change_when_locked(path):
            locks.append(path);self.changed_registration();yield
        assistant=MagicMock();assistant.errors={}
        runtime=MagicMock();runtime.status.return_value={'state':'running','error':None}
        with patch.object(teams_reply,'InstanceLock',side_effect=change_when_locked), \
                patch.object(teams_reply,'OAuthClient') as oauth, patch.object(teams_reply,'TokenVault') as vault, \
                patch.object(teams_reply,'GraphClient'),patch.object(teams_reply,'Assistant',return_value=assistant), \
                patch.object(teams_reply,'WebhookRuntime') as runtime_type:
            runtime_type.return_value.__enter__.return_value=runtime
            self.assertEqual(teams_reply.main(['--config',str(self.path),'run','--once']),0)
        expected=state_directory(self.path,json.loads(self.path.read_text()))
        self.assertEqual(locks,[self.root/'worker.lock'])
        self.assertEqual([call.args[0] for call in vault.call_args_list],
                         [expected/'tokens.dpapi',expected/'channel-tokens.dpapi',expected/'file-tokens.dpapi'])
        self.assertEqual(oauth.call_args.args[0]['state_dir'],str(expected))
        self.assertEqual(runtime_type.call_args.args[-1],expected)
        self.assertTrue((expected/'delivery.sqlite3').exists());self.assertTrue((expected/'status.json').exists())
        self.assertFalse((self.root/'delivery.sqlite3').exists());self.assertFalse((self.root/'status.json').exists())

    def test_status_uses_selected_profile_and_never_shows_original_history(self):
        self.save();(self.root/'status.json').write_text('{"original":true}')
        self.changed_registration()
        output=io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(teams_reply.main(['--config',str(self.path),'status']),0)
        self.assertEqual(output.getvalue().strip(),'No worker cycle recorded yet.')

    def read_status(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(teams_reply.main(['--config', str(self.path), 'status']), 0)
        return json.loads(output.getvalue())

    def test_status_after_worker_exit_reads_retained_counts_without_restarting(self):
        self.save()
        at = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        with subprocess.Popen([sys.executable, '-c', 'pass']) as departed:
            departed.wait(timeout=10)
        report = {'at': at, 'pid': departed.pid, 'running': True, 'state': 'answering', 'phase': 'answering',
                  'connection': {'state': 'running'}, 'delivery': {'queued': 9}}
        (self.root/'status.json').write_text(json.dumps(report))
        from contextlib import closing
        with closing(sqlite3.connect(self.root/'delivery.sqlite3')) as db, db:
            db.execute('create table messages(state text)')
            db.executemany('insert into messages values (?)', [('queued',), ('queued',), ('generating',)])
        with patch.object(teams_reply, 'run_worker') as run, patch.object(teams_reply, 'Store') as writer:
            status = self.read_status()
        self.assertEqual(status['state'], 'stopped')
        self.assertIs(status['running'], False)
        self.assertEqual(status['at'], at)
        self.assertNotIn('connection', status)
        self.assertEqual(status['delivery'], {'queued': 2, 'generating': 1})
        run.assert_not_called()
        writer.assert_not_called()

    def test_status_requires_fresh_heartbeat_and_exact_process_identity(self):
        self.save()
        now = datetime.now(timezone.utc)
        from teams_assistant.recovery import process_identity
        identity = process_identity(os.getpid())
        self.assertTrue(identity)
        report = {'at': now.isoformat(), 'pid': os.getpid(), 'process_identity': identity,
                  'started_at': (now-timedelta(minutes=5)).isoformat(), 'state':'listening',
                  'phase':'listening','running':True,'connection':{'state':'running'}}
        for changes, expected in [({}, 'listening'), ({'process_identity':'previous'}, 'stopped'),
                                  ({'at':(now-timedelta(minutes=3)).isoformat()}, 'stale')]:
            with self.subTest(expected=expected):
                (self.root/'status.json').write_text(json.dumps({**report, **changes}))
                actual = self.read_status()
                self.assertEqual(actual['state'], expected)
                self.assertNotIn('process_identity', actual)
                if expected != 'listening':
                    self.assertNotIn('connection', actual)

    def test_invalid_profile_anchor_is_rejected_before_authentication(self):
        self.config['legacy_registration']='../escape';self.save()
        with patch.object(teams_reply,'OAuthClient') as oauth:
            self.assertEqual(teams_reply.main(['--config',str(self.path),'login']),1)
        oauth.assert_not_called()

    def test_doctor_uses_selected_registration_vault_without_signing_in(self):
        self.save();self.changed_registration()
        with patch.object(teams_reply,'OAuthClient') as oauth, patch.object(teams_reply,'TokenVault') as vault, \
                patch.object(teams_reply,'Knowledge'), patch.object(teams_reply,'LocalAI'), \
                patch.object(teams_reply,'doctor') as doctor:
            self.assertEqual(teams_reply.main(['--config',str(self.path),'doctor']),0)
        expected=state_directory(self.path,json.loads(self.path.read_text()))
        self.assertEqual([call.args[0] for call in vault.call_args_list],
                         [expected/'tokens.dpapi',expected/'channel-tokens.dpapi',expected/'file-tokens.dpapi'])
        oauth.return_value.login.assert_not_called();doctor.assert_called_once()

    def test_optional_channel_login_uses_separate_vault_and_lock_without_refreshing_chat(self):
        self.save();token=self.root/'tokens.dpapi';token.write_bytes(b'base-token-fixture')
        base=MagicMock();base.status.return_value={'signed_in':True,'identity_id':'owner'}
        channel=MagicMock();channel.status.return_value={'signed_in':True,'identity_id':'owner',
            'scopes':' '.join(sorted(teams_reply.CHANNEL_SCOPES))}
        with teams_reply.InstanceLock(self.root/'worker.lock'):
            with patch.object(teams_reply,'OAuthClient',side_effect=[base,channel]) as oauth, \
                    patch.object(teams_reply,'TokenVault') as vault,patch.object(teams_reply,'GraphClient') as graph:
                graph.return_value.me.return_value={'id':'owner'}
                result=teams_reply.login_channels(self.config,self.root)
        self.assertTrue(result['signed_in']);channel.login.assert_called_once()
        base.login.assert_not_called();base.access_token.assert_not_called()
        graph.assert_called_once_with(channel)
        self.assertEqual([call.args[0] for call in vault.call_args_list],
                         [self.root/'tokens.dpapi',self.root/'channel-tokens.dpapi'])
        self.assertEqual(set(oauth.call_args_list[1].args[0]['graph_scopes']),teams_reply.CHANNEL_SCOPES)
        self.assertEqual(token.read_bytes(),b'base-token-fixture')

    def test_optional_channel_login_rejects_wrong_owner_and_incomplete_grants(self):
        for returned_owner,grants in [('other',' '.join(teams_reply.CHANNEL_SCOPES)),('owner','User.Read')]:
            with self.subTest(owner=returned_owner,grants=grants):
                base=MagicMock();base.status.return_value={'signed_in':True,'identity_id':'owner'}
                channel=MagicMock();channel.status.return_value={'signed_in':True,'identity_id':returned_owner,'scopes':grants}
                with patch.object(teams_reply,'OAuthClient',side_effect=[base,channel]), \
                        patch.object(teams_reply,'TokenVault'),patch.object(teams_reply,'GraphClient') as graph:
                    graph.return_value.me.return_value={'id':returned_owner}
                    with self.assertRaises(ValueError):teams_reply.login_channels(self.config,self.root)
                base.access_token.assert_not_called()

    def test_optional_channel_login_requires_base_signin_and_cli_uses_registration_profile(self):
        base=MagicMock();base.status.return_value={'signed_in':False}
        with patch.object(teams_reply,'OAuthClient',return_value=base) as oauth, \
                patch.object(teams_reply,'TokenVault'),patch.object(teams_reply,'GraphClient') as graph:
            with self.assertRaises(ValueError):teams_reply.login_channels(self.config,self.root)
        self.assertEqual(oauth.call_count,1);graph.assert_not_called()
        self.save();self.changed_registration()
        with patch.object(teams_reply,'protect_directory'),patch.object(teams_reply,'login_channels') as login, \
                patch.object(teams_reply,'InstanceLock') as worker_lock,redirect_stdout(io.StringIO()):
            self.assertEqual(teams_reply.main(['--config',str(self.path),'login','--channels']),0)
        expected=state_directory(self.path,json.loads(self.path.read_text()))
        self.assertEqual(login.call_args.args[1],expected);worker_lock.assert_not_called()

    def test_channel_signin_rejects_base_owner_changed_during_consent(self):
        base=MagicMock();base.status.side_effect=[{'signed_in':True,'identity_id':'owner'},
            {'signed_in':True,'identity_id':'different-owner'}]
        channel=MagicMock();channel.status.return_value={'signed_in':True,'identity_id':'owner',
            'scopes':' '.join(teams_reply.CHANNEL_SCOPES)}
        with patch.object(teams_reply,'OAuthClient',side_effect=[base,channel]), \
                patch.object(teams_reply,'TokenVault'),patch.object(teams_reply,'GraphClient') as graph:
            graph.return_value.me.return_value={'id':'owner'}
            with self.assertRaises(ValueError):teams_reply.login_channels(self.config,self.root)
        base.access_token.assert_not_called()

    def test_cli_replace_anchors_existing_registration_and_never_moves_private_data(self):
        self.save();original=self.root/'tokens.dpapi';original.write_bytes(b'fixture-original')
        (self.root/'.git').mkdir()
        args=['--config',str(self.path),'configure','--replace','--client-id',
              '33333333-3333-4333-8333-333333333333','--tenant-id',self.config['tenant_id'],
              '--projects-root',str(self.root),'--webhook-mode','automatic']
        with redirect_stdout(io.StringIO()):self.assertEqual(teams_reply.main(args),0)
        changed=teams_reply.load_config(self.path)
        self.assertEqual(changed['legacy_registration'],registration_key(self.config))
        self.assertEqual(changed['webhook']['mode'],'automatic')
        self.assertNotEqual(Path(changed['state_dir']),self.root)
        self.assertEqual(original.read_bytes(),b'fixture-original')
        # A subsequent switch retains the original anchor, including switch back.
        args[args.index('33333333-3333-4333-8333-333333333333')]=self.config['client_id']
        with redirect_stdout(io.StringIO()):self.assertEqual(teams_reply.main(args),0)
        self.assertEqual(Path(teams_reply.load_config(self.path)['state_dir']),self.root)
        self.assertEqual(original.read_bytes(),b'fixture-original')

    def test_active_global_lock_prevents_cli_registration_replace(self):
        self.save();before=self.path.read_bytes();(self.root/'.git').mkdir()
        with teams_reply.InstanceLock(self.root/'worker.lock'):
            self.assertEqual(teams_reply.main(['--config',str(self.path),'configure','--replace',
                '--client-id','33333333-3333-4333-8333-333333333333','--tenant-id',self.config['tenant_id'],
                '--projects-root',str(self.root)]),1)
        self.assertEqual(self.path.read_bytes(),before)

    def test_full_configure_shares_edit_lock_order_and_preserves_behavior_and_unknown_fields(self):
        from teams_assistant.state import StateError
        self.config.update(reply_behavior={'length':'detailed'},unknown={'keep':'value'})
        self.save();(self.root/'.git').mkdir()
        lock=teams_reply.config_edit_lock;observed=[]
        @contextmanager
        def ordered(path):
            try:
                with teams_reply.InstanceLock(self.root/'worker.lock'):held=False
            except StateError:held=True
            observed.append(held)
            with lock(path):yield
        with patch.object(teams_reply,'config_edit_lock',side_effect=ordered),redirect_stdout(io.StringIO()):
            result=teams_reply.main(['--config',str(self.path),'configure','--replace',
                '--client-id',self.config['client_id'],'--tenant-id',self.config['tenant_id'],
                '--projects-root',str(self.root)])
        self.assertEqual(result,0);self.assertEqual(observed,[True])
        saved=json.loads(self.path.read_text())
        self.assertEqual(saved['reply_behavior'],{'length':'detailed'})
        self.assertEqual(saved['unknown'],{'keep':'value'})

    def test_worker_reloads_preferences_at_idle_without_reconnecting_or_changing_other_settings(self):
        from teams_assistant.behavior_settings import behavior_revision,merge_behavior_settings
        self.save();initial=teams_reply.load_config(self.path)
        changed=merge_behavior_settings(self.config,{'length':'detailed'})
        changed['provider']='claude'
        self.path.write_text(json.dumps(changed),encoding='utf-8')
        assistant=MagicMock();assistant.errors={}
        runtime=MagicMock();runtime.status.return_value={'state':'running','error':None}
        store=MagicMock();store.counts.return_value={};store.pending.return_value=[]
        with patch.object(teams_reply,'Assistant',return_value=assistant),patch.object(teams_reply,'GraphClient'), \
                patch.object(teams_reply,'WebhookRuntime') as runtime_type:
            runtime_type.return_value.__enter__.return_value=runtime
            self.assertEqual(teams_reply.run_worker(initial,self.root,MagicMock(),MagicMock(),MagicMock(),store,
                                                   once=True,config_path=self.path),0)
        runtime_type.assert_called_once();assistant.initialize.assert_called_once()
        assistant.apply_reply_behavior.assert_called_once()
        preferences,revision=assistant.apply_reply_behavior.call_args.args
        self.assertEqual(preferences['length'],'detailed')
        self.assertEqual(revision,behavior_revision(changed))
        self.assertEqual(initial['provider'],'auto')
        status=json.loads((self.root/'status.json').read_text())
        self.assertEqual(status['applied_behavior_revision'],revision)
        self.assertIsNone(status['behavior_reload_error'])

    def test_run_uses_notification_intake_without_legacy_poll_cycle(self):
        self.config['webhook']={'public_url':'https://notify.example.test/teams','port':8791};self.save()
        assistant=MagicMock();assistant.errors={}
        runtime=MagicMock();runtime.status.return_value={'state':'running','error':None}
        with patch.object(teams_reply,'protect_directory'), patch.object(teams_reply,'OAuthClient'), \
                patch.object(teams_reply,'GraphClient'), patch.object(teams_reply,'Assistant',return_value=assistant), \
                patch.object(teams_reply,'WebhookRuntime') as runtime_type:
            runtime_type.return_value.__enter__.return_value=runtime
            self.assertEqual(teams_reply.main(['--config',str(self.path),'run','--once']),0)
        assistant.initialize.assert_called_once();runtime.step.assert_called_once()
        assistant.process.assert_called_once_with(5,wait=True)   # --once returns only after its answers finish.
        assistant.cycle.assert_not_called();assistant.poll_chats.assert_not_called();assistant.poll_channels.assert_not_called()
        status=json.loads((self.root/'status.json').read_text(encoding='utf-8'))
        self.assertFalse(status['running']);self.assertEqual(status['transport'],'webhook')
        self.assertIsInstance(status['pid'],int);self.assertTrue(status['started_at'])

    def test_live_loop_never_waits_for_a_task_run(self):
        assistant=MagicMock();assistant.errors={}
        runtime=MagicMock();runtime.status.return_value={'state':'running','error':None}
        runtime.wait.side_effect=KeyboardInterrupt
        store=MagicMock();store.counts.return_value={};store.pending.return_value=[]
        with patch.object(teams_reply,'Assistant',return_value=assistant),patch.object(teams_reply,'GraphClient'), \
                patch.object(teams_reply,'WebhookRuntime') as runtime_type:
            runtime_type.return_value.__enter__.return_value=runtime
            with self.assertRaises(KeyboardInterrupt):
                teams_reply.run_worker(self.config,self.root,MagicMock(),MagicMock(),MagicMock(),store)
        assistant.process.assert_called_once_with(5,wait=False)

    def test_failed_owned_runtime_closes_before_backoff_restart_without_polling(self):
        from teams_assistant.recovery import Backoff
        self.save()
        assistant=MagicMock();assistant.errors={}
        store=MagicMock();store.counts.return_value={};store.pending.return_value=[]
        events=[];now=[1000.0]
        first=MagicMock();first.status.return_value={'state':'relay_failed'}
        second=MagicMock();second.step.side_effect=KeyboardInterrupt
        @contextmanager
        def runtime(*args,**kwargs):
            index=len([item for item in events if item.startswith('open')])
            events.append('open'+str(index))
            try:yield first if index==0 else second
            finally:events.append('close'+str(index))
        def sleep(seconds):
            self.assertIn('close0',events)
            now[0]+=seconds
        with patch.object(teams_reply,'Assistant',return_value=assistant), \
                patch.object(teams_reply,'GraphClient'),patch.object(teams_reply,'WebhookRuntime',side_effect=runtime), \
                patch.object(teams_reply,'Backoff',side_effect=lambda:Backoff(clock=lambda:now[0])), \
                patch.object(teams_reply.time,'time',side_effect=lambda:now[0]), \
                patch.object(teams_reply.time,'sleep',side_effect=sleep):
            with self.assertRaises(KeyboardInterrupt):
                teams_reply.run_worker(self.config,self.root,MagicMock(),MagicMock(),MagicMock(),store)
        self.assertEqual(events,['open0','close0','open1','close1'])
        self.assertEqual(now[0],1005)
        self.assertEqual(assistant.initialize.call_count,2)
        assistant.cycle.assert_not_called();assistant.poll_chats.assert_not_called()
        status=json.loads((self.root/'status.json').read_text())
        self.assertIn('reconnecting',[event['phase'] for event in status['events']])

    def test_authentication_failure_is_visible_without_browser_or_retry_storm(self):
        self.save()
        assistant=MagicMock();assistant.initialize.side_effect=teams_reply.ApiError('fixture',status=401)
        store=MagicMock();store.counts.return_value={}
        with patch.object(teams_reply,'Assistant',return_value=assistant),patch.object(teams_reply,'GraphClient'), \
                patch.object(teams_reply,'WebhookRuntime') as runtime:
            self.assertEqual(teams_reply.run_worker(self.config,self.root,MagicMock(),MagicMock(),MagicMock(),store,once=True),1)
        runtime.assert_not_called()
        status=json.loads((self.root/'status.json').read_text())
        self.assertIn('authentication_required',[event['phase'] for event in status['events']])
        self.assertGreaterEqual(status['recovery']['next_attempt'],teams_reply.time.time()+290)

    def test_windows_acl_commands_are_hidden(self):
        self.assertEqual(teams_reply.hidden_process_options(),{})
        with patch.object(teams_reply.os,'name','nt'):
            self.assertEqual(teams_reply.hidden_process_options(),{'creationflags':0x08000000})


if __name__=='__main__':unittest.main()
