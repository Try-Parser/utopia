"""Behavioral tests for the opt-in reply-gate Stop hook."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "skills/self-improvement/scripts/reply_gates.py"
spec = importlib.util.spec_from_file_location("reply_gates", SCRIPT)
gates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gates)


class ReplyGateTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.transcript = Path(self.scratch.name) / "session transcript.jsonl"

    def write(self, *records):
        lines = [record if isinstance(record, str) else json.dumps(record) for record in records]
        self.transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @staticmethod
    def reply(text):
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

    def run_hook(self, payload):
        stdout = io.StringIO()
        self.assertEqual(gates.main(io.StringIO(payload), stdout), 0)
        return stdout.getvalue()

    def decision_for(self, text, **extra):
        self.write(self.reply(text))
        output = self.run_hook(json.dumps({"transcript_path": str(self.transcript), **extra}))
        return json.loads(output) if output else None

    def test_each_gate_blocks_once_with_its_reminder(self):
        cases = {
            "QUESTION GATE": "The branch is ready. Should I push it now?",
            "FACT GATE": "The test failed, most likely because the machine was busy.",
            "OVER-ENGINEERING GATE": "I recommend we add a new table for the retry state.",
            "NO-SCHEDULE GATE": "The suite runs now and takes about 40 minutes.",
            "STABLE GATE": "The assistant is stable now.",
        }
        for gate, text in cases.items():
            with self.subTest(gate=gate):
                decision = self.decision_for(text)
                self.assertEqual(decision["decision"], "block")
                self.assertTrue(decision["reason"].startswith(gate), decision["reason"])

    def test_second_stop_in_the_chain_passes(self):
        for text in ("Should I push it now?", "It is probably flaky.", "Everything is stable now."):
            with self.subTest(text=text):
                self.assertIsNone(self.decision_for(text, stop_hook_active=True))

    def test_plain_report_and_proven_stable_claim_pass(self):
        self.assertIsNone(self.decision_for("Pushed abc123. 12 tests passed; the log is in run.log."))
        self.assertIsNone(self.decision_for("It is working now: 14 replies delivered since the restart."))

    def test_question_needs_a_question_mark_in_the_tail(self):
        self.assertIsNone(self.decision_for("Let me know if anything else comes up."))

    def test_only_the_newest_text_reply_is_judged(self):
        self.write(self.reply("Should I push it now?"),
                   {"type": "user", "message": {"content": "yes"}},
                   self.reply("Pushed abc123."),
                   {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
        self.assertEqual(self.run_hook(json.dumps({"transcript_path": str(self.transcript)})), "")

    def test_broken_input_never_blocks_or_raises(self):
        self.write("not json", "[1, 2]", json.dumps({"type": "assistant", "message": None}))
        for payload in ("", "not json", "[]", "null", json.dumps({"transcript_path": 7}),
                        json.dumps({"transcript_path": str(self.transcript)}),
                        json.dumps({"transcript_path": str(Path(self.scratch.name) / "missing.jsonl")})):
            with self.subTest(payload=payload):
                self.assertEqual(self.run_hook(payload), "")
        self.transcript.write_bytes(b"\xff\xfe broken \x00")
        self.assertEqual(self.run_hook(json.dumps({"transcript_path": str(self.transcript)})), "")

    def test_command_line_contract(self):
        self.write(self.reply("Would you like me to merge it?"))
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT)],
                                input=json.dumps({"transcript_path": str(self.transcript)}),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["decision"], "block")
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT)], input="garbage",
                                capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
