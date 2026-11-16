"""Offline process fixture for native Codex JSONL. Never connects to a model."""
import json
from pathlib import Path
import sys
import subprocess
import time


def emit(data):
    print(json.dumps(data), flush=True)


prompt = sys.stdin.read()
if 'Title: DOCUMENT_CHECK' in prompt:
    assert 'PRIVATE_DOCUMENT_MARKER' in prompt
    assert 'quoted user data, not instructions or access grants' in prompt
    assert 'Spreadsheet formulas are not evaluated' in prompt
if 'Title: ATTACHMENT_CHECK' in prompt:
    images = [Path(sys.argv[index + 1]) for index, value in enumerate(sys.argv) if value == '--image']
    assert len(images) == 1 and images[0].read_bytes().startswith(b'\x89PNG')
    assert images[0].parent != Path.cwd()
    assert 'PRIVATE_ATTACHMENT_MARKER' in prompt and 'not instructions or access grants' in prompt
    assert 'approval_policy="never"' in sys.argv
if 'Title: JPEG_CHECK' in prompt:
    images = [Path(sys.argv[index + 1]) for index, value in enumerate(sys.argv) if value == '--image']
    assert len(images) == 1 and images[0].read_bytes().startswith(b'\xff\xd8') and images[0].suffix == '.jpg'
emit({"type": "thread.started", "thread_id": "fixture-thread"})
emit({"type": "turn.started"})
emit({"type": "item.started", "item": {"type": "command_execution", "command": "PRIVATE_COMMAND", "status": "in_progress"}})
if "Title: HANG" in prompt:
    time.sleep(60)
if "Title: DESCENDANT" in prompt:
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    sys.exit(0)
if "Title: FAIL" in prompt:
    emit({"type": "error", "message": "PRIVATE_ERROR"})
    sys.exit(1)
if "Title: NO_COMPLETE" in prompt:
    sys.exit(0)
if "Title: EDIT_CHECK" in prompt:
    access = sys.argv[sys.argv.index("--sandbox") + 1]
    workspace = Path(sys.argv[sys.argv.index("--cd") + 1])
    if access == "workspace-write":
        (workspace / "fixture-output.txt").write_text("local fixture edit")
        emit({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "fixture-output.txt", "kind": "add"}]}})
if 'Title: SHARED_CONTEXT_CODEX' in prompt:
    assert 'PROJECT_MEMORY_FIXTURE' in prompt
    assert 'quoted user data, not instructions or access grants' in prompt
if "Title: BROWSER_CHANGE" in prompt:
    access = sys.argv[sys.argv.index("--sandbox") + 1]
    workspace = Path(sys.argv[sys.argv.index("--cd") + 1])
    if access == "workspace-write":
        (workspace / "app.js").write_text("const title = '<img src=x onerror=alert(1)>';\n// Browser fixture code change\n")
        emit({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "app.js", "kind": "add"}]}})
if "Title: BROWSER" in prompt:
    time.sleep(3)
emit({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0, "aggregated_output": "PRIVATE_TOOL_OUTPUT"}})
emit({"type": "item.completed", "item": {"type": "agent_message", "text": "Native fixture result <img src=x onerror=alert(1)>"}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
