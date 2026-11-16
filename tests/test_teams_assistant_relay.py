"""Offline relay integrity, process ownership and output-boundary scenarios."""
import hashlib
import ctypes
import gc
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
relay = importlib.import_module("teams_assistant.relay")
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.win32_types import JOB_TYPES
BANNER = b"2026-10-29T12:00:00Z INF |  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |\n"
CREATED_LINE = b"2026-10-29T12:00:00Z INF |  https://synthetic-split.trycloudflare.com  |\n"


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.private = Path(self.temporary.name)
        self.payload = b"synthetic-executable-not-run"
        self.url = "https://github.com/cloudflare/cloudflared/releases/download/2026.10.1/cloudflared-windows-amd64.exe"
        self.metadata = {"tag_name": "2026.10.1", "assets": [{"name": "cloudflared-windows-amd64.exe",
                         "size": len(self.payload), "digest": "sha256:" + hashlib.sha256(self.payload).hexdigest(),
                         "browser_download_url": self.url}]}
        self.fetch = Mock(side_effect=lambda url, limit: json.dumps(self.metadata).encode() if url == relay.RELEASE_API else self.payload)

    def resolve(self):
        return relay.executable(self.private, system="Windows", machine="AMD64", which=lambda *args, **kw: None, fetch=self.fetch)

    def test_official_download_is_verified_and_cached_binary_rechecked(self):
        target = self.resolve()
        self.assertEqual(target.read_bytes(), self.payload)
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list], [relay.RELEASE_API, self.url])
        self.fetch.reset_mock()
        self.assertEqual(self.resolve(), target)
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list], [relay.RELEASE_API])
        target.write_bytes(b"modified executable")
        self.assertEqual(self.resolve().read_bytes(), self.payload)
        self.assertEqual(self.fetch.call_args_list[-1].args[0], self.url)

    def test_release_digest_size_origin_and_ambiguity_fail_closed(self):
        changes = ({"digest": "sha256:" + "0" * 64}, {"digest": None},
                   {"size": relay.DOWNLOAD_LIMIT + 1}, {"size": True},
                   {"browser_download_url": "https://evil.example/cloudflared.exe"})
        original = self.metadata["assets"][0].copy()
        for value in changes:
            with self.subTest(value=value):
                self.metadata["assets"] = [{**original, **value}]
                with self.assertRaises(relay.RelayError):
                    self.resolve()
        self.metadata["assets"] = [original, original]
        with self.assertRaises(relay.RelayError):
            self.resolve()
        self.assertFalse(list(self.private.rglob("*.exe")))

    def test_installed_binary_does_not_download_and_current_directory_not_searched(self):
        installed = self.private / "cloudflared.exe"
        installed.write_bytes(b"already installed")
        which = Mock(return_value=str(installed))
        self.assertEqual(relay.executable(self.private, system="Windows", which=which, fetch=self.fetch), installed)
        self.assertNotIn(str(Path.cwd()), which.call_args.kwargs["path"].split(os.pathsep))
        self.fetch.assert_not_called()

    def test_unsupported_download_platform_never_guesses_an_executable(self):
        with self.assertRaises(relay.RelayError):
            relay.executable(self.private, system="Windows", machine="arm64", which=lambda *args, **kw: None, fetch=self.fetch)
        self.fetch.assert_not_called()

    def test_redirects_allow_only_fixed_https_release_hosts(self):
        for url in ("http://github.com/file", "https://github.com.evil.example/file",
                    "https://github.com@evil.example/file", "https://github.com:8443/file",  # ai-department-allow: email (synthetic URL userinfo attack)
                    "https://127.0.0.1/file", "https://github.com/file#fragment"):
            with self.subTest(url=url), self.assertRaises(relay.RelayError):
                relay._download_url(url)
        self.assertEqual(relay._download_url("https://release-assets.githubusercontent.com/asset?signature=x"),
                         "https://release-assets.githubusercontent.com/asset?signature=x")

    def test_download_body_and_total_time_are_bounded(self):
        class Response(io.BytesIO):
            def geturl(self):
                return relay.RELEASE_API
        opener = Mock()
        opener.open.return_value = Response(b"x" * 11)
        with self.assertRaisesRegex(relay.RelayError, "size limit"):
            relay._read(relay.RELEASE_API, 10, opener=opener)
        opener.open.return_value = Response(b"x")
        ticks = iter((0, 91))
        with self.assertRaisesRegex(relay.RelayError, "timed out"):
            relay._read(relay.RELEASE_API, 10, opener=opener, clock=lambda: next(ticks))

    def tunnel(self, *, attach_error=False, output=True):
        process = Mock()
        process.pid = 12345
        process.poll.return_value = None
        process.stdout = Mock()
        job = Mock()
        if attach_error:
            job.attach_and_resume.side_effect = relay.RelayError("job failed")
        popen = Mock(return_value=process)
        tunnel = relay.QuickTunnel(self.private, resolve=lambda value: self.private / "installed.exe",
                                  popen=popen, job_factory=lambda: job)
        if output:
            def announce():
                tunnel.url = "https://synthetic-quick-tunnel.trycloudflare.com/teams/notifications"
                tunnel.ready.set()
            tunnel._read_output = announce
        return tunnel, process, job, popen

    def test_child_is_suspended_and_job_attached_before_start_returns(self):
        tunnel, process, job, popen = self.tunnel()
        with patch.object(relay.platform, "system", return_value="Windows"):
            result = tunnel.start(8791)
        self.assertEqual(result, tunnel.url)
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--url") + 1], "http://127.0.0.1:8791")
        self.assertIn("--no-autoupdate", command)
        self.assertFalse(popen.call_args.kwargs["shell"])
        self.assertTrue(popen.call_args.kwargs["creationflags"] & 4)
        job.attach_and_resume.assert_called_once_with(process)
        self.assertTrue(tunnel.alive())
        tunnel.close()
        job.close.assert_called_once()
        process.terminate.assert_called_once()
        self.assertFalse(tunnel.alive())

    def test_job_failure_kills_suspended_child_and_never_advertises_url(self):
        tunnel, process, job, popen = self.tunnel(attach_error=True)
        with patch.object(relay.platform, "system", return_value="Windows"), self.assertRaises(relay.RelayError):
            tunnel.start(8791)
        process.terminate.assert_called_once()
        job.close.assert_called_once()
        self.assertIsNone(tunnel.url)

    def test_timeout_closes_job_and_owned_process(self):
        tunnel, process, job, popen = self.tunnel()
        tunnel._read_output = lambda: None
        with patch.object(relay.platform, "system", return_value="Windows"), self.assertRaises(relay.RelayError):
            tunnel.start(8791, timeout=0.01)
        job.close.assert_called_once()
        process.terminate.assert_called_once()

    def test_command_does_not_inherit_cloudflared_tokens_or_user_routes(self):
        tunnel, process, job, popen = self.tunnel()
        with patch.dict(os.environ, {"TUNNEL_TOKEN": "synthetic-private", "CLOUDFLARED_CONFIG": "somewhere",
                                     "OPENAI_API_KEY": "synthetic-provider-private"}), patch.object(relay.platform, "system", return_value="Windows"):
            tunnel.start(8791)
        environment = popen.call_args.kwargs["env"]
        self.assertNotIn("TUNNEL_TOKEN", environment)
        self.assertNotIn("CLOUDFLARED_CONFIG", environment)
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertEqual(Path(environment["USERPROFILE"]), self.private / "relay")
        self.assertEqual((self.private / "relay" / "empty-config.yml").read_text(), "{}\n")
        tunnel.close()

    def test_output_reader_handles_large_and_split_logs_without_retaining_logs(self):
        tunnel, process, job, popen = self.tunnel(output=False)
        tunnel.process = process
        blocks = iter((b"x" * 100000 + b"\n", BANNER[:70], BANNER[70:] + CREATED_LINE[:60], CREATED_LINE[60:], b""))
        with patch.object(relay.os, "read", side_effect=lambda *args: next(blocks)):
            tunnel._read_output()
        self.assertEqual(tunnel.url, "https://synthetic-split.trycloudflare.com/teams/notifications")
        self.assertTrue(tunnel.ready.is_set())
        self.assertFalse(hasattr(tunnel, "logs"))

    def test_error_api_url_cannot_signal_created_relay_or_readiness(self):
        tunnel, process, job, popen = self.tunnel(output=False)
        blocks = iter((b'2026-10-29T12:00:00Z ERR Error requesting quick Tunnel: Post "https://api.trycloudflare.com/tunnel": unavailable\n', b""))
        with patch.object(relay.platform, "system", return_value="Windows"), patch.object(relay.os, "read", side_effect=lambda *args: next(blocks)):
            with self.assertRaises(relay.RelayError):
                tunnel.start(8791)
        self.assertIsNone(tunnel.url)
        job.close.assert_called_once()
        process.terminate.assert_called_once()

    def test_error_before_success_banner_uses_only_associated_created_host(self):
        tunnel, process, job, popen = self.tunnel(output=False)
        tunnel.process = process
        blocks = iter((b'2026-10-29T12:00:00Z ERR Post "https://api.trycloudflare.com/tunnel": failed\n', BANNER, CREATED_LINE, b""))
        with patch.object(relay.os, "read", side_effect=lambda *args: next(blocks)):
            tunnel._read_output()
        self.assertEqual(tunnel.url, "https://synthetic-split.trycloudflare.com/teams/notifications")

    def test_success_banner_never_accepts_reserved_or_malformed_url_lines(self):
        lines = (b"| https://api.trycloudflare.com |", b"| https://api-v2.trycloudflare.com |",
                 b"| https://synthetic.trycloudflare.com.evil.example |", b"| https://synthetic.trycloudflare.com@evil.example |",  # ai-department-allow: email (synthetic URL userinfo attack)
                 b"| https://synthetic.trycloudflare.com:443 |", b"| https://synthetic.trycloudflare.com/path |",
                 b"Error requesting https://synthetic.trycloudflare.com", b"| https://edge.trycloudflare.com |")
        for line in lines:
            with self.subTest(line=line):
                tunnel, process, job, popen = self.tunnel(output=False)
                tunnel.process = process
                blocks = iter((BANNER, b"2026-10-29T12:00:00Z INF " + line + b"\n", b""))
                with patch.object(relay.os, "read", side_effect=lambda *args: next(blocks)):
                    tunnel._read_output()
                self.assertIsNone(tunnel.url)

    def test_url_without_banner_or_after_unrelated_error_is_not_creation(self):
        for chunks in ((CREATED_LINE, b""), (BANNER, b"2026-10-29T12:00:00Z ERR failed\n", CREATED_LINE, b"")):
            tunnel, process, job, popen = self.tunnel(output=False)
            tunnel.process = process
            blocks = iter(chunks)
            with patch.object(relay.os, "read", side_effect=lambda *args: next(blocks)):
                tunnel._read_output()
            self.assertIsNone(tunnel.url)

    def test_exited_child_is_not_reported_healthy(self):
        tunnel, process, job, popen = self.tunnel()
        with patch.object(relay.platform, "system", return_value="Windows"):
            tunnel.start(8791)
        process.poll.return_value = 1
        self.assertFalse(tunnel.alive())
        tunnel.close()

    def test_known_connection_health_transitions_ignore_raw_error_urls(self):
        tunnel,process,job,popen=self.tunnel(output=False)
        tunnel._health_record(b'2026-10-29T12:00:00Z INF Registered tunnel connection connIndex=0 protocol=http2')
        self.assertEqual(tunnel.connection_status()['state'],'connected')
        tunnel._health_record(b'2026-10-29T12:00:01Z ERR request failed https://private.invalid connIndex=0')
        self.assertEqual(tunnel.connection_status()['state'],'connected')
        tunnel._health_record(b'2026-10-29T12:00:02Z ERR Connection terminated connIndex=0')
        self.assertEqual(tunnel.connection_status()['state'],'disconnected')
        tunnel._health_record(b'2026-10-29T12:00:03Z INF Registered tunnel connection connIndex=0 protocol=http2')
        self.assertEqual(tunnel.connection_status()['generation'],1)
        tunnel._health_record(b'2026-10-29T12:00:04Z INF Registered tunnel connection connIndex=1 protocol=http2')
        tunnel._health_record(b'2026-10-29T12:00:05Z ERR Connection terminated connIndex=0')
        self.assertEqual(tunnel.connection_status()['state'],'connected')
        self.assertEqual(set(tunnel.connection_status()),{'state','generation','disconnected_seconds'})


class WindowsJobTypeResourcesTests(unittest.TestCase):
    def test_repeated_jobs_reuse_ctypes_layouts_but_own_fresh_settings_and_handles(self):
        self.assertIs(relay._windows_job_types(),JOB_TYPES)
        class Win32:
            def __init__(self):
                self.next_handle=100
                self.live={};self.jobs=[];self.settings=[];self.entry_types=set();self.pointer_types=set()
                self.CreateJobObjectW=Mock(side_effect=lambda *_args:self.allocate('job'))
                self.SetInformationJobObject=Mock(side_effect=self.configure)
                self.AssignProcessToJobObject=Mock(return_value=1)
                self.CloseHandle=Mock(side_effect=self.close)
                self.CreateToolhelp32Snapshot=Mock(side_effect=lambda *_args:self.allocate('snapshot'))
                self.OpenThread=Mock(side_effect=lambda *_args:self.allocate('thread'))
                self.ResumeThread=Mock(return_value=1)
                self.Thread32First=Mock(side_effect=self.first_thread)
                self.Thread32Next=Mock(return_value=0)

            def allocate(self,kind):
                self.next_handle+=1;handle=self.next_handle;self.live[handle]=kind
                if kind=='job':self.jobs.append(handle)
                return handle

            def configure(self,handle,information,pointer,size):
                settings=pointer._obj
                if information!=9 or settings.basic.flags!=0x2000 or size!=ctypes.sizeof(settings):
                    raise AssertionError('Job kill-on-close layout changed')
                self.settings.append(settings)
                return 1

            def first_thread(self,snapshot,pointer):
                entry=pointer._obj
                if entry.size!=ctypes.sizeof(entry):raise AssertionError('Thread snapshot layout changed')
                entry.pid=42;entry.tid=7
                self.entry_types.add(type(entry))
                self.pointer_types.add(self.Thread32First.argtypes[1])
                return 1

            def close(self,handle):
                del self.live[handle]
                return 1

        api=Win32();process=SimpleNamespace(pid=42,_handle=12345)
        with patch.object(ctypes,'WinDLL',return_value=api,create=True):
            warm=relay._WindowsJob();warm.attach_and_resume(process);warm.close()
            del warm;gc.collect()
            baseline=len(ctypes._pointer_type_cache)
            for _ in range(100):
                job=relay._WindowsJob()
                try:job.attach_and_resume(process)
                finally:job.close()
            del job;gc.collect()
            self.assertEqual(len(ctypes._pointer_type_cache),baseline)
        self.assertEqual(len(api.entry_types),1)
        self.assertEqual(len(api.pointer_types),1)
        self.assertEqual(len({type(settings) for settings in api.settings}),1)
        self.assertEqual(len({id(settings) for settings in api.settings}),101)
        self.assertEqual(len(set(api.jobs)),101)
        self.assertEqual(api.live,{})
        self.assertEqual(api.AssignProcessToJobObject.call_count,101)
        self.assertEqual(api.ResumeThread.call_count,101)


if __name__ == "__main__":
    unittest.main()
