"""Offline evidence extraction and read-only trust-boundary regression checks."""

import dataclasses
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import knowledge, sources


class KnowledgeTests(unittest.TestCase):
    def test_background_git_commands_do_not_open_windows_consoles(self):
        @contextmanager
        def child(*args, **kwargs):
            yield type('Child', (), {'stdout': io.BytesIO(b'fixture'), 'wait': lambda self, **options: 0})()
        with patch.object(knowledge.subprocess,'CREATE_NO_WINDOW',0x08000000,create=True), \
                patch.object(sources,'owned_process',side_effect=child) as run:
            self.assertEqual(knowledge._git(Path('/synthetic-project'),'rev-parse','HEAD'),b'fixture')
        self.assertEqual(run.call_args.kwargs['creationflags'],0x08000000)
        self.assertEqual(run.call_args.kwargs['stdin'],subprocess.DEVNULL)

    def test_git_capture_caps_large_output_and_releases_readers(self):
        command = [sys.executable, '-c', 'import os; os.write(1,b"x"*8388608)']
        before = {thread.ident for thread in threading.enumerate()}
        tracemalloc.start()
        try:
            for _ in range(8):
                with self.assertRaisesRegex(ValueError, 'exceeds limit'):
                    knowledge._git_output(command, dict(os.environ), 32768)
            _current, peak = tracemalloc.get_traced_memory()
            self.assertLess(peak, 2 * 1024 * 1024)
        finally:
            tracemalloc.stop()
        self.assertEqual(before, {thread.ident for thread in threading.enumerate()})

    def test_git_capture_deadline_releases_a_silent_child_and_pipe(self):
        command = [sys.executable, '-c', 'import time; time.sleep(30)']
        before = {thread.ident for thread in threading.enumerate()}
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            knowledge._git_output(command, dict(os.environ), 1024, timeout=.2)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(before, {thread.ident for thread in threading.enumerate()})

    def test_git_reader_start_failure_explicitly_closes_the_pipe(self):
        output = io.BytesIO(b'fixture')
        @contextmanager
        def child(*args, **kwargs):
            yield type('Child', (), {'stdout': output})()
        with patch.object(sources, 'owned_process', side_effect=child), \
                patch.object(knowledge.threading.Thread, 'start', side_effect=RuntimeError('fixture start failure')):
            with self.assertRaisesRegex(OSError, 'reader could not start'):
                knowledge._git_output(['git'], {}, 1024)
        self.assertTrue(output.closed)

    def test_git_start_exception_after_reader_begins_cancels_and_joins_it(self):
        output = io.BytesIO(b'x' * 1024 * 1024)
        before = {thread.ident for thread in threading.enumerate()}
        start = threading.Thread.start
        @contextmanager
        def child(*args, **kwargs):
            yield type('Child', (), {'stdout': output})()
        def start_then_fail(thread):
            start(thread)
            raise RuntimeError('fixture post-start failure')
        with patch.object(sources, 'owned_process', side_effect=child), \
                patch.object(knowledge.threading.Thread, 'start', new=start_then_fail):
            with self.assertRaisesRegex(OSError, 'reader could not start'):
                knowledge._git_output(['git'], {}, 1024)
        self.assertTrue(output.closed)
        self.assertEqual(before, {thread.ident for thread in threading.enumerate()})

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")  # ai-department-allow: email — synthetic Git author.
        self.git("config", "core.autocrlf", "false")
        self.git("config", "remote.origin.url", "https://username:PRIVATE_REMOTE_PASSWORD@bitbucket.org/team/project.git")  # ai-department-allow: email — synthetic credential-removal fixture.
        self.write("src/billing.py", "def invoice():\n    return 'WEB billing uses durable invoice records'\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture baseline")
        self.config = {"repositories": [{"root": str(self.repo), "name": "WEB", "aliases": ["copilot"]}]}
        self.env = self.base / "private.env"
        self.env.write_text('ATLASSIAN_SITE=https://example.atlassian.net\nATLASSIAN_EMAIL=private@example.invalid\nATLASSIAN_TOKEN="PRIVATE_TOKEN_VALUE"\nUNRELATED_PASSWORD=DO_NOT_READ\n', encoding="utf-8")  # ai-department-allow: email — synthetic credential fixture.
        self.remote = {"base_url": "https://example.atlassian.net", "env_file": str(self.env), "projects": ["ENG"], "spaces": ["WEB"]}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout.decode().strip()

    def write(self, relative, text):
        file = self.repo / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "More fixtures")

    def jira_issue(self, key="ENG-123", project="ENG"):
        return {"key": key, "fields": {"project": {"key": project}, "summary": "Billing recovery", "status": {"name": "Waiting for QA"}, "updated": "2026-10-29T00:00:00Z", "description": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Retain billing retries after restart."}]}]}}}

    def test_local_tracked_evidence_is_immutable_pinned_and_remote_credentials_removed(self):
        evidence = knowledge.Knowledge(self.config).search("How does WEB billing invoice work?")
        self.assertEqual(len(evidence), 1)
        source = evidence[0]
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(source.origin, "local")
        self.assertIn("https://bitbucket.org/team/project/src/" + head + "/src/billing.py", source.url)
        self.assertIn("2:     return", source.text)
        self.assertIn("not proof of a remote merge", source.text)
        self.assertNotIn("PRIVATE_REMOTE_PASSWORD", repr(source))
        self.assertNotIn(str(self.repo), repr(source))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            source.title = "changed"

    def test_local_work_document_available_without_tracking_and_not_duplicated_when_tracked(self):
        self.write('notes/billing.md', 'Durable invoice rollback design notes.')
        responder = knowledge.Knowledge(self.config)
        sources = responder.search('invoice rollback')
        notes = [source for source in sources if 'rollback design' in source.text]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].origin, 'document')
        self.assertEqual(notes[0].url, '')
        self.commit()
        sources = responder.search('invoice rollback')
        notes = [source for source in sources if 'rollback design' in source.text]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].origin, 'local')

    def test_legacy_code_search_keeps_safe_logic_after_credential_statement_redaction(self):
        self.write('src/service.py', 'token = request.headers.get("Authorization")\npassword = "ACTUAL_CODE_CREDENTIAL_CANARY"\ndef recover():\n    return "DURABLE_WORK_LOGIC_CANARY"\n')
        self.commit()
        sources = knowledge.Knowledge(self.config).search('DURABLE_WORK_LOGIC_CANARY')
        self.assertIn('DURABLE_WORK_LOGIC_CANARY', repr(sources))
        self.assertNotIn('ACTUAL_CODE_CREDENTIAL_CANARY', repr(sources))
        self.assertTrue(any('4:     return' in source.text for source in sources))

    def test_uncommitted_content_never_gets_false_immutable_link(self):
        self.write("src/billing.py", "# billing hotfix is uncommitted\n")
        source = knowledge.Knowledge(self.config).search("billing")[0]
        self.assertIn("uncommitted", source.title)
        self.assertEqual(source.url, "")

    def test_private_generated_untracked_binary_secret_and_oversized_content_excluded(self):
        for name in (".claude/memory.md", ".codex/auth.json", ".env.local", "private/secrets.py", "node_modules/dependency.js", "logs/debug.txt", "AGENTS.md", "memory.md", "credentials.json"):  # ai-department-allow: internal-host — synthetic excluded filename .env.local.
            self.write(name, "billing PRIVATE_CANARY")
        self.write("src/untracked.py", "billing UNTRACKED_CANARY")
        self.write("src/huge.py", "billing " + "x" * knowledge.MAX_FILE)
        self.write("src/binary.py", "billing\0BINARY_CANARY")
        self.write("src/auth.py", (
            "# billing authorization example\naccess_token = 'PRIVATE_SECRET_CANARY'\n"
            "# Contact private.person@example.invalid\n"  # ai-department-allow: email — synthetic PII redaction fixture.
            "-----BEGIN PRIVATE KEY-----\nKEY_BODY_CANARY\n-----END PRIVATE KEY-----\n"  # ai-department-allow: private-key — inert PEM redaction canary.
            "url='postgresql://user:URI_PASSWORD_CANARY@"
            "db.local/db'\n"  # ai-department-allow: internal-host — synthetic URL redaction fixture.
            "<password>XML_PASSWORD_CANARY</password>\n"
        ))
        self.git("add", ".")
        self.git("reset", "--", "src/untracked.py")
        self.git("commit", "-qm", "Exclusion fixtures")
        sources = knowledge.Knowledge(self.config).search("billing")
        combined = repr(sources)
        for canary in ("PRIVATE_CANARY", "UNTRACKED_CANARY", "BINARY_CANARY", "PRIVATE_SECRET_CANARY", "private.person@example.invalid", "KEY_BODY_CANARY", "URI_PASSWORD_CANARY", "XML_PASSWORD_CANARY"):  # ai-department-allow: email — synthetic PII must never reach evidence.
            self.assertNotIn(canary, combined)
        self.assertIn("[redacted sensitive line]", combined)
        self.assertIn("[email]", combined)

    def test_symlink_files_and_parent_symlinks_cannot_escape_root(self):
        outside = self.base / "outside.py"
        outside.write_text("billing OUTSIDE_CANARY", encoding="utf-8")
        self.write("src/link.py", "billing placeholder")
        self.commit()
        (self.repo / "src/link.py").unlink()
        try:
            (self.repo / "src/link.py").symlink_to(outside)
        except OSError:
            self.skipTest("Host does not permit symlinks")
        self.assertNotIn("OUTSIDE_CANARY", repr(knowledge.Knowledge(self.config).search("billing")))
        alternative = self.base / "linked-root"
        alternative.symlink_to(self.repo, target_is_directory=True)
        responder = knowledge.Knowledge({"repositories": [{"root": str(alternative)}]})
        self.assertEqual(responder.search("billing"), [])
        self.assertEqual(responder.status()["local"]["state"], "degraded")

    def test_approved_jira_and_confluence_are_bounded_and_scope_checked(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append((url, headers, max_bytes))
            if "/rest/api/3/search/jql?" in url:
                return {"issues": [self.jira_issue(), self.jira_issue("OTHER-9", "OTHER")], "nextPageToken": "https://evil.invalid/private"}
            return {"results": [{"content": {"id": "77", "title": "WEB recovery", "space": {"key": "WEB"}, "version": {"number": 3}}, "excerpt": "Billing <em>recovery</em> is durable", "url": "https://evil.invalid"}, {"content": {"id": "88", "title": "Private", "space": {"key": "OTHER"}}, "excerpt": "PRIVATE_CANARY"}], "_links": {"next": "https://evil.invalid/token"}}
        responder = knowledge.Knowledge({**self.config, "atlassian": self.remote}, transport=transport)
        sources = responder.search('billing ") OR project=OTHER -- recovery')
        self.assertEqual({source.origin for source in sources}, {"local", "jira", "confluence"})
        self.assertNotIn("PRIVATE_CANARY", repr(sources))
        self.assertTrue(all(urllib.parse.urlsplit(url).hostname == "example.atlassian.net" for url, _, _ in calls))
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(limit == knowledge.MAX_JSON for _, _, limit in calls))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0][0]).query)["jql"][0]
        self.assertTrue(query.startswith('project in ("ENG") AND text ~ "'))
        self.assertNotIn('project=OTHER', query)
        remote = next(item for item in sources if item.origin == "confluence")
        self.assertEqual(remote.url, "https://example.atlassian.net/wiki/spaces/WEB/pages/77")
        self.assertIn("full page not retrieved", remote.text)
        self.assertEqual(responder.status()["jira"]["state"], "available")
        self.assertNotIn("PRIVATE_TOKEN_VALUE", repr(sources) + repr(responder.status()))

    def test_direct_issue_uses_key_endpoint_and_never_other_projects(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            return self.jira_issue() if "/issue/" in url else {"results": []}
        responder = knowledge.Knowledge({"atlassian": self.remote}, transport=transport)
        sources = responder.search("Check ENG-123 and OTHER-9")
        self.assertEqual(len(sources), 1)
        self.assertIn("/rest/api/3/issue/ENG-123?", calls[0])
        self.assertFalse(any("issue/OTHER" in url for url in calls))
        self.assertEqual(sources[0].url, "https://example.atlassian.net/browse/ENG-123")

    def test_remote_failure_preserves_local_and_reports_source_specific_failure(self):
        def transport(url, headers, max_bytes):
            if "/rest/api/3/" in url:
                raise urllib.error.HTTPError(url, 403, "PRIVATE_TOKEN_VALUE", None, None)
            return {"results": []}
        responder = knowledge.Knowledge({**self.config, "atlassian": self.remote}, transport=transport)
        self.assertEqual([source.origin for source in responder.search("billing")], ["local"])
        status = responder.status()
        self.assertEqual(status["jira"]["state"], "unavailable")
        self.assertEqual(status["confluence"]["state"], "available")
        self.assertNotIn("PRIVATE_TOKEN_VALUE", json.dumps(status))
        status["jira"]["state"] = "forged"
        self.assertEqual(responder.status()["jira"]["state"], "unavailable")

    def test_untrusted_origins_and_credential_site_mismatches_make_no_requests(self):
        for site in ("http://example.atlassian.net", "https://127.0.0.1", "https://example.atlassian.net.evil.invalid", "https://user:secret@example.atlassian.net", "https://example.atlassian.net/path", "https://other.atlassian.net"):  # ai-department-allow: email — synthetic credential-bearing URL rejection fixture.
            with self.subTest(site=site):
                transport = unittest.mock.Mock(side_effect=AssertionError("Must not issue GET"))
                responder = knowledge.Knowledge({**self.config, "atlassian": {**self.remote, "base_url": site}}, transport=transport)
                self.assertEqual([source.origin for source in responder.search("billing")], ["local"])
                self.assertEqual(responder.status()["jira"]["reason"], "credential_configuration")
                transport.assert_not_called()

    def test_default_transport_rejects_redirects_and_oversized_json(self):
        with self.assertRaises(ValueError):
            knowledge._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.invalid")
        responder = knowledge.Knowledge({"atlassian": self.remote}, transport=lambda *args: {"issues": [], "padding": "x" * knowledge.MAX_JSON})
        self.assertEqual(responder.search("billing"), [])
        self.assertEqual(responder.status()["jira"]["state"], "unavailable")

    def test_missing_allowlists_disable_connectors_even_with_credentials(self):
        transport = unittest.mock.Mock(side_effect=AssertionError("No scope, no GET"))
        responder = knowledge.Knowledge({"atlassian": {**self.remote, "projects": [], "spaces": []}}, transport=transport)
        self.assertEqual(responder.search("billing"), [])
        self.assertEqual(responder.status()["jira"]["state"], "disabled")
        self.assertEqual(responder.status()["confluence"]["state"], "disabled")
        transport.assert_not_called()

    def test_confluence_expanded_body_remains_scoped_and_markup_removed(self):
        def transport(url, headers, max_bytes):
            if "/rest/api/3/" in url:
                return {"issues": []}
            return {"results": [{"content": {"id": "77", "title": "Billing pipeline", "space": {"key": "WEB"}, "body": {"view": {"value": "<p>Billing uses a durable outbox.</p>"}}}, "excerpt": "Short highlight"}]}
        sources = knowledge.Knowledge({"atlassian": self.remote}, transport=transport).search("billing")
        self.assertEqual(len(sources), 1)
        self.assertIn("bounded page content", sources[0].text)
        self.assertIn("Billing uses a durable outbox.", sources[0].text)
        self.assertNotIn("<p>", sources[0].text)

    def test_inherited_git_config_and_hooks_cannot_run_from_retrieval(self):
        sentinel = self.base / "hook-ran"
        hook = self.repo / ".git/hooks/post-checkout"
        hook.write_text("#!/bin/sh\ntouch '" + str(sentinel) + "'\n", encoding="utf-8")
        hook.chmod(0o755)
        with patch.dict("os.environ", {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "touch " + str(sentinel)}):
            sources = knowledge.Knowledge(self.config).search("billing")
        self.assertEqual(len(sources), 1)
        self.assertFalse(sentinel.exists())

    def test_twenty_first_named_repository_is_retained_and_prioritized_before_scan_bounds(self):
        repositories = [{"root": str(self.repo), "name": "Other" + str(number)} for number in range(20)]
        target = self.base / "payment-project"
        target.mkdir()
        (target / "billing.md").write_text("Criticalbilling invoices use durable records.", encoding="utf-8")
        for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Target fixture")):  # ai-department-allow: email — synthetic Git author.
            subprocess.run(["git", "-C", str(target), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        repositories.append({"root": str(target), "name": "Payments", "aliases": ["criticalbilling"]})
        responder = knowledge.Knowledge({"repositories": repositories})
        with patch.object(knowledge, "MAX_FILES", 1):
            sources = responder.search("criticalbilling invoice")
        self.assertEqual(responder.status()["local"]["repositories"], 21)
        self.assertTrue(responder.status()["local"]["bounded"])
        self.assertEqual(len(sources), 1)
        self.assertIn("Payments: billing.md", sources[0].title)

    def test_configuration_over_one_hundred_repositories_is_rejected_not_silently_truncated(self):
        with self.assertRaisesRegex(ValueError, "100 approved"):
            knowledge.Knowledge({"repositories": self.config["repositories"] * 101})

    def test_confluence_preserves_mixed_case_approved_space_keys(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            if "/rest/api/3/" in url:
                return {"issues": []}
            return {"results": [{"content": {"id": "77", "title": "Architecture", "space": {"key": "Architectu"}}, "excerpt": "Billing architecture"}, {"content": {"id": "78", "title": "Specifications", "space": {"key": "ProdSpecs"}}, "excerpt": "Billing product requirements"}, {"content": {"id": "79", "title": "Other", "space": {"key": "ARCHITECTU"}}, "excerpt": "Wrong exact key"}]}
        responder = knowledge.Knowledge({"atlassian": {**self.remote, "spaces": ["Architectu", "ProdSpecs"]}}, transport=transport)
        sources = responder.search("billing")
        self.assertEqual(len(sources), 2)
        self.assertEqual({source.id for source in sources}, {"confluence-77", "confluence-78"})
        self.assertEqual(responder.status()["confluence"]["state"], "available")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[-1]).query)["cql"][0]
        self.assertIn('space in ("Architectu","ProdSpecs")', query)
        self.assertIn("/wiki/spaces/Architectu/pages/77", sources[0].url)

    def test_datadog_failure_is_evidence_only_when_investigation_requested(self):
        responder = knowledge.Knowledge(self.config)
        normal = responder.search("Explain WEB billing")
        self.assertFalse(any(source.origin == "datadog" for source in normal))
        investigation = responder.search("Investigate WEB billing error in Datadog")
        availability = next(source for source in investigation if source.id == "availability-datadog")
        self.assertIn("not queried", availability.text)
        self.assertEqual(responder.status()["datadog"]["state"], "unconfigured")
        self.assertTrue(any(source.origin == "local" for source in investigation))

    def test_datadog_investigation_reserves_source_budget_without_raw_query_hints(self):
        responder = knowledge.Knowledge(self.config)
        source = lambda prefix, number: knowledge.Source(prefix + str(number), "Fixture", "Safe source", "", prefix)
        with patch.object(responder, "_local", return_value=[source("local", n) for n in range(8)]), \
                patch.object(responder.datadog, "search", return_value=[source("datadog", n) for n in range(4)]):
            sources = responder.search("Datadog error")
        self.assertEqual(sum(item.origin == "local" for item in sources), 4)
        self.assertEqual(sum(item.origin == "datadog" for item in sources), 4)
        self.assertLessEqual(len(sources), 12)

    def test_original_investigation_intent_survives_ticket_only_classifier_hint(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            return self.jira_issue() if "/issue/" in url else {"results": []}
        responder = knowledge.Knowledge({**self.config, "atlassian": self.remote}, transport=transport)
        original = "Investigate ENG-123 in Datadog; preserve trace 1234567890123456"
        with patch.object(responder.datadog, "search", wraps=responder.datadog.search) as search:
            sources = responder.search(original, hints=("ENG-123",))
        self.assertEqual(search.call_args.args[0], original + "\nENG-123")
        self.assertTrue(any("/rest/api/3/issue/ENG-123?" in url for url in calls))
        self.assertTrue(any(source.id == "availability-datadog" for source in sources))

    def test_historical_ticket_key_near_end_of_full_classifier_hint_resolves_direct_issue(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            return self.jira_issue() if "/issue/" in url else {"results": []}
        responder = knowledge.Knowledge({**self.config, "atlassian": self.remote}, transport=transport)
        hint = "historical billing context " * 25 + "ENG-123"
        self.assertGreater(len(hint), 80)
        responder.search("Why did the earlier booking fail?", hints=(hint,))
        self.assertTrue(any("/rest/api/3/issue/ENG-123?" in url for url in calls))
        self.assertFalse(any("/search/jql?" in url for url in calls))

    def test_original_long_question_and_complete_thousand_character_hint_are_bounded(self):
        responder = knowledge.Knowledge(self.config)
        original = "Investigate " + "context " * 600 + "trace 0123456789abcdef0123456789abcdef"
        hint = "q" * 993 + "ENG-123"
        self.assertEqual(len(hint), 1000)
        with patch.object(responder.datadog, "search", return_value=[]) as search:
            responder.search(original, hints=(hint,))
        combined = search.call_args.args[0]
        self.assertEqual(combined, original + "\n" + hint)
        self.assertLessEqual(len(combined), 12000)
        with self.assertRaises(ValueError):
            responder.search(original, hints=("q" * 1001,))

    def test_final_source_cleaner_uses_shared_sensitive_material_detector(self):
        credential = "sk" + "-" + "A" * 13
        self.assertNotIn(credential, knowledge._clean("Error ID: " + credential))
        self.assertEqual(knowledge._clean("Error ID: error-12345"), "Error ID: error-12345")

    def test_connected_activity_query_really_checks_jira_without_local_or_activity_shortcut(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            return self.jira_issue()
        responder = knowledge.Knowledge({'atlassian': self.remote}, transport=transport)
        with patch.object(responder.activity, 'search', side_effect=AssertionError('No activity reroute')), \
                patch.object(responder, '_local', side_effect=AssertionError('No repository sweep')):
            sources = responder.search_connected('DSM yesterday: what is the current ENG-123 ticket status?')
        self.assertEqual([source.origin for source in sources], ['jira'])
        self.assertEqual(len(calls), 1)
        self.assertIn('/issue/ENG-123?', calls[0])
        self.assertIn('not proof of owner work', sources[0].text)
        self.assertEqual(responder.status()['confluence']['state'], 'not_requested')
        self.assertEqual(responder.status()['jira']['state'], 'available')

    def test_linked_ticket_enrichment_is_exact_bounded_scoped_and_never_incident_sweep(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            key = urllib.parse.urlsplit(url).path.rsplit('/', 1)[-1]
            return self.jira_issue(key)
        responder = knowledge.Knowledge({'atlassian': self.remote}, transport=transport)
        with patch.object(responder.datadog, 'search', side_effect=AssertionError('No unrelated Datadog scan')):
            rows = responder.search_connected('ENG-123 OTHER-9 ENG-124', issue_keys=('ENG-123', 'OTHER-9', 'ENG-124'))
        self.assertEqual([source.id for source in rows], ['jira-ENG-123', 'jira-ENG-124'])
        self.assertEqual(len(calls), 2)
        self.assertFalse(any('/wiki/' in url or '/search/' in url or 'OTHER-9' in url for url in calls))
        self.assertEqual(responder.status()['datadog']['state'], 'not_requested')
        with self.assertRaises(ValueError):
            responder.search_connected('work', issue_keys=('ENG-1', 'ENG-2', 'ENG-3', 'ENG-4'))
        calls.clear()
        self.assertEqual(responder.search_connected('OTHER-9', issue_keys=('OTHER-9',)), [])
        self.assertEqual(calls, [])

    def test_connected_topic_routes_documents_and_preserves_actual_incident_intent(self):
        calls = []
        def transport(url, headers, max_bytes):
            calls.append(url)
            return {'issues': []} if '/rest/api/3/' in url else {'results': []}
        responder = knowledge.Knowledge({'atlassian': self.remote}, transport=transport)
        question = 'Investigate WEB billing errors using the recovery runbook'
        with patch.object(responder.datadog, 'search', return_value=[]) as datadog_search:
            responder.search_connected(question)
        self.assertTrue(any('/wiki/' in url for url in calls))
        self.assertTrue(any('/rest/api/3/' in url for url in calls))
        self.assertEqual(datadog_search.call_args.args[0].strip(), question)

    def test_connected_sensitive_query_and_greeting_never_reach_connectors(self):
        transport = unittest.mock.Mock(side_effect=AssertionError('No remote call'))
        responder = knowledge.Knowledge({'atlassian': self.remote}, transport=transport)
        with self.assertRaises(ValueError):
            responder.search_connected('password="SYNTHETIC_PRIVATE_CREDENTIAL"')
        with patch.object(responder.datadog, 'search', side_effect=AssertionError('No Datadog sweep')):
            self.assertEqual(responder.search_connected('Hello!'), [])
        self.assertEqual(responder.status()['connected']['state'], 'not_requested')
        transport.assert_not_called()


if __name__ == "__main__":
    unittest.main()
