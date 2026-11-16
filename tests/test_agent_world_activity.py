"""Shared deterministic activity and privacy contracts; no provider/model calls."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


A = load("agent_world_activity")
D = load("agent_world_discovery")
P = load("agent_world_providers")
H = load("agent_world_codex_hook")
I = load("install_agent_world_codex_hook")
SESSION = "01234567-89ab-cdef-0123-456789abcdef"


class ActivityContractTests(unittest.TestCase):
    def test_versioned_golden_vectors_and_checksum(self):
        path = ROOT / "tests/fixtures/activity-routing-v7.json"
        self.assertEqual(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
                         "8cc103f534b65278ce147facac7dcce57a4b4447a5693f2615cce1d5f54e3325")
        contract = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(contract["version"], 7)
        for case in contract["cases"]:
            with self.subTest(case=case["id"]):
                self.assertEqual(A.classify(**case["input"]), case["expected"])

    def test_bounded_invalid_shapes_no_execution_or_private_output(self):
        cyclic = {}; cyclic["self"] = cyclic
        for value in (cyclic, {"private": "x" * 32769}, ["pytest"], 42):
            self.assertEqual(A.classify("Bash", value)["reason"], "invalid")
        for value in (None, {}, [], 42):
            self.assertIsNone(A.assistant_intent(value))
        for role in A.ROLES:
            projection = A.classify("Read", {"file_path": "PRIVATE_PATH"}, declared_role=role)
            self.assertEqual(projection["role"], role)
            self.assertNotIn("PRIVATE", json.dumps(projection))
            self.assertIn(projection["label"], A.LABELS)

    def test_native_command_lifecycle_retains_actual_activity_not_mission_role(self):
        adapter = P.EventAdapter("codex", "read-only", role="builder")
        for cmd, action in (("pytest -q PRIVATE_PATH", "testing"), ("npm audit", "auditing")):
            first = adapter.events({"type": "item.started", "item": {"id": "one", "type": "command_execution", "command": cmd}})
            last = adapter.events({"type": "item.completed", "item": {"id": "one", "type": "command_execution", "exit_code": 1, "aggregated_output": "PRIVATE_RESULT"}})
            self.assertEqual(first[-1]["action"], action)
            self.assertEqual(last[-1], {"kind": "activity", "text": "Command failed", "action": action})
            self.assertNotIn("PRIVATE", json.dumps(first + last))
        self.assertEqual(adapter.declared_role, "builder")
        self.assertEqual(adapter.access, "read-only")
        self.assertEqual(adapter.events({"type": "turn.completed"}), [{"kind": "completed"}])

    def test_native_assistant_intent_read_and_actual_edit_override(self):
        adapter = P.EventAdapter("claude", "workspace-write", role="builder")
        records = adapter.events({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "I will review the code changes now."},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "PRIVATE_PATH"}}]}})
        self.assertEqual(records[0]["action"], "reviewing")
        records = adapter.events({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "PRIVATE_PATH"}}]}})
        self.assertEqual(records[0]["action"], "coding")
        self.assertNotIn("PRIVATE", json.dumps(records))

    def test_hook_classifies_arguments_locally_and_exports_allowlist(self):
        event = {"hook_event_name": "PreToolUse", "session_id": SESSION, "cwd": "/work/fixture",  # ai-department-allow: session-export (synthetic fixture)
                 "turn_id": "PRIVATE_TURN", "tool_name": "exec_command",
                 "tool_input": {"cmd": "docker compose run --rm tooling pytest PRIVATE_PATH"},
                 "prompt": "PRIVATE_PROMPT", "transcript_path": "PRIVATE_TRANSCRIPT"}
        projection = H.project_event(event)
        self.assertEqual((projection["role"], projection["action"]), ("qa", "testing"))
        self.assertEqual(set(projection), {"provider", "sessionId", "state", "workspace", "pid", "role", "taskId", "action", "taskLabel"})
        self.assertNotIn("PRIVATE", json.dumps(projection))
        self.assertEqual(H.project_event({**event, "hook_event_name": "Stop"})["state"], "idle")
        self.assertEqual(H.project_event({**event, "hook_event_name": "SessionEnd"})["state"], "ended")

    def test_installed_hook_dependency_works_with_isolated_python(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            I.install(home, 8790)
            destination = home / "hooks/agent_world_codex_hook.py"
            dependency = destination.with_name("agent_world_activity.py")
            self.assertEqual(dependency.read_bytes(), (ROOT / "scripts/agent_world_activity.py").read_bytes())
            event = {"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": "Bash",  # ai-department-allow: session-export (synthetic fixture)
                     "tool_input": {"command": "npm audit PRIVATE_VALUE"}}
            code = "import json,runpy,sys; m=runpy.run_path(sys.argv[1]); print(json.dumps(m['project_event'](json.loads(sys.argv[2]))))"
            process = subprocess.run([sys.executable, "-I", "-c", code, str(destination), json.dumps(event)],
                                     cwd=home, capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(json.loads(process.stdout)["action"], "auditing")
            self.assertNotIn("PRIVATE", process.stdout)


class TranscriptActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.codex = self.root / "codex"; self.codex.mkdir()
        self.claude = self.root / "claude"; self.claude.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def project(self, provider, rows, specialist=None):
        root = self.codex if provider == "Codex" else self.claude
        path = root / (SESSION + ".jsonl")
        at = D.timestamp()
        path.write_text("".join(json.dumps({"timestamp": at, **row}) + "\n" for row in rows), encoding="utf-8")
        record = {"provider": provider, "path": path, "key": SESSION, "specialistRole": specialist}
        return D.tool_activity(record, root, time.time())

    def test_codex_nested_execution_six_departments_latest_operation_and_lifecycle(self):
        start = {"type": "event_msg", "payload": {"type": "task_started"}}
        for tool, args, role in (("exec_command", {"cmd": "pytest -q PRIVATE_PATH"}, "qa"),
                                 ("exec_command", {"cmd": "semgrep scan PRIVATE_PATH"}, "security"),
                                 ("mcp__figma__get_design_context", {}, "designer"),
                                 ("update_plan", {}, "planner"),
                                 ("apply_patch", "PRIVATE_PATCH", "builder")):
            call = {"type": "response_item", "payload": {"type": "function_call", "name": tool, "arguments": json.dumps(args)}}
            projected = self.project("Codex", [start, call])
            self.assertEqual(projected["role"], role)
            self.assertNotIn("PRIVATE", json.dumps(projected))
        intent = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking code changes now"}]}}
        read = {"type": "response_item", "payload": {"type": "function_call", "name": "Read", "arguments": "{}"}}
        self.assertEqual(self.project("Codex", [start, intent, read])["role"], "reviewer")
        nested = {"type": "response_item", "payload": {"type": "custom_tool_call", "namespace": "functions", "name": "exec", "input": 'const r=await tools.exec_command({cmd:"docker run image pytest -q"});'}}
        self.assertEqual(self.project("Codex", [start, nested])["action"], "testing")
        edit = {"type": "response_item", "payload": {"type": "function_call", "name": "apply_patch", "arguments": "PRIVATE_PATCH"}}
        self.assertEqual(self.project("Codex", [start, nested, edit])["action"], "coding")
        complete = {"type": "event_msg", "payload": {"type": "task_complete"}}
        self.assertEqual(self.project("Codex", [start, nested, edit, complete])["status"], "event-waiting")

    def test_claude_context_and_original_specialist_actual_operation_precedence(self):
        def assistant(blocks):
            return {"type": "assistant", "sessionId": SESSION, "message": {"content": blocks}}  # ai-department-allow: session-export (synthetic fixture)
        read = assistant([{"type": "tool_use", "name": "Read", "input": {"file_path": "PRIVATE_TEST.py"}}])
        commentary = assistant([{"type": "text", "text": "Checking dependencies now"}])
        projected = self.project("Claude Code", [commentary, read], "reviewer")
        self.assertEqual((projected["role"], projected["action"]), ("security", "auditing"))
        self.assertNotIn("PRIVATE", json.dumps(projected))
        user = {"type": "user", "sessionId": SESSION, "message": {"content": "I will run tests"}}  # ai-department-allow: session-export (synthetic fixture)
        self.assertEqual(self.project("Claude Code", [user, read])["action"], "research")
        command = assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}])
        self.assertEqual(self.project("Claude Code", [command], "reviewer")["role"], "qa")

    def test_codex_poll_retains_only_corresponding_real_command_role(self):
        start = {"type": "event_msg", "payload": {"type": "task_started"}}
        command = {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "call-one", "arguments": '{"cmd":"pytest PRIVATE_TEST"}'}}
        output = {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call-one", "output": '{"session_id":123,"output":"PRIVATE_RESULT"}'}}  # ai-department-allow: session-export (synthetic terminal handle)
        poll = {"type": "response_item", "payload": {"type": "custom_tool_call", "namespace": "functions", "name": "exec", "input": 'const r=await tools.write_stdin({session_id:123});'}}
        result = self.project("Codex", [start, command, output, poll])
        self.assertEqual((result["role"], result["action"]), ("qa", "testing"))
        self.assertNotIn("PRIVATE", json.dumps(result))
        unknown = {**poll, "payload": {**poll["payload"], "input": 'await tools.write_stdin({session_id:999});'}}
        self.assertEqual(self.project("Codex", [start, command, output, unknown])["action"], "command")

    def test_provider_role_metadata_is_fallback_and_original_identity_survives(self):
        path = self.codex / (SESSION + ".jsonl")
        at = D.timestamp()
        rows = [{"type": "session_meta", "payload": {"id": SESSION, "cwd": "/work/fixture", "agent_role": "reviewer", "agent_nickname": "PRIVATE_NICKNAME"}},
                {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest PRIVATE_PATH"}'}}]
        path.write_text("".join(json.dumps({"timestamp": at, **row}) + "\n" for row in rows), encoding="utf-8")
        scanner = D.Discovery(self.codex, self.claude, collector=lambda: ([], False), interval=0)
        projected = scanner.view()["entries"][0]
        self.assertEqual((projected["role"], projected["reportedRole"], projected["action"]), ("qa", "reviewer", "testing"))
        self.assertNotIn("PRIVATE", json.dumps(projected))

    def test_generic_old_hook_cannot_erase_observed_testing_or_human_wait(self):
        path = self.codex / (SESSION + ".jsonl")
        at = D.timestamp()
        rows = [{"type": "session_meta", "payload": {"id": SESSION, "cwd": "/work/fixture"}},
                {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest PRIVATE_PATH"}'}}]
        def save():
            path.write_text("".join(json.dumps({"timestamp": at, **row}) + "\n" for row in rows), encoding="utf-8")
        save()
        scanner = D.Discovery(self.codex, self.claude, collector=lambda: ([{"pid": 23, "name": "codex", "args": ["codex", "--session-id", SESSION]}], False), interval=0)
        original = scanner.view()["entries"][0]
        scanner.heartbeat({"provider": "Codex", "sessionId": SESSION, "workspace": "/work/fixture", "pid": None,  # ai-department-allow: session-export (synthetic fixture)
                           "state": "working", "role": "builder", "taskId": "old-hook", "action": "command", "taskLabel": "Running a command"})
        current = scanner.view()["entries"][0]
        self.assertEqual((current["status"], current["role"], current["action"]), ("event-working", "qa", "testing"))
        self.assertEqual(current["transcriptRevision"], original["transcriptRevision"])
        rows.append({"type": "response_item", "payload": {"type": "function_call", "name": "request_user_input", "call_id": "human-one", "arguments": '{"question":"PRIVATE_QUESTION?"}'}})
        save()
        stop = H.project_event({"hook_event_name": "Stop", "session_id": SESSION, "cwd": "/work/fixture"})  # ai-department-allow: session-export (synthetic fixture)
        scanner.heartbeat(stop)
        current = scanner.view()["entries"][0]
        self.assertEqual(current["status"], "event-waiting")
        self.assertTrue(current["awaitingHuman"], "a generic Stop never answers a real question")
        self.assertNotIn("PRIVATE", json.dumps(current))
        scanner.heartbeat(H.project_event({"hook_event_name": "SessionEnd", "session_id": SESSION, "cwd": "/work/fixture"}))  # ai-department-allow: session-export (synthetic fixture)
        current = scanner.view()["entries"][0]
        self.assertEqual(current["status"], "adapter-ended")
        self.assertFalse(current["awaitingHuman"])

    def test_completed_open_turn_hook_is_idle_and_keeps_transcript_reference(self):
        path = self.codex / (SESSION + ".jsonl")
        rows = [{"type": "session_meta", "payload": {"id": SESSION, "cwd": "/work/fixture"}},
                {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "apply_patch", "arguments": "PRIVATE_PATCH"}},
                {"type": "event_msg", "payload": {"type": "task_complete"}}]
        path.write_text("".join(json.dumps({"timestamp": D.timestamp(), **row}) + "\n" for row in rows), encoding="utf-8")
        scanner = D.Discovery(self.codex, self.claude, collector=lambda: ([{"pid": 23, "name": "codex", "args": ["codex", "--session-id", SESSION]}], False), interval=0)
        original = scanner.view()["entries"][0]
        self.assertEqual(original["recentEvents"][-1]["label"], "Turn finished")
        scanner.heartbeat(H.project_event({"hook_event_name": "Stop", "session_id": SESSION, "cwd": "/work/fixture"}))  # ai-department-allow: session-export (synthetic fixture)
        current = scanner.view()["entries"][0]
        self.assertEqual(current["status"], "adapter-idle")
        self.assertEqual(current["transcriptRevision"], original["transcriptRevision"])
        self.assertFalse(current["awaitingHuman"])


if __name__ == "__main__":
    unittest.main()
