import json
import subprocess
from pathlib import Path

import pytest

from bridge.config import Config
from bridge.db import connect
from bridge.gbridge import may_need_guard
from bridge.hooks import find_codex_stdin_refusal, find_kill_by_name_refusal, handle_pre_tool_use
from bridge.install import convert_event_to_command, list_guard_globs

REFUSED = [
    'codex exec -o out.txt "review it"',
    'cd work && codex exec -o f "p"',
    "codex e 'p'",
    "timeout 900 codex exec p",
    "/usr/local/bin/codex exec p",
    "env CODEX_HOME=/x codex exec p",
    "codex -C /tmp exec p",
    "codex -c model_reasoning_effort=high exec 'review it'",
    "codex --model=x exec p",
    "codex exec '<task>review it</task>'",
    "codex exec p 2>&1",
    "printf p; codex exec p",
    "(echo x) </dev/null; codex exec p",
]
ALLOWED = [
    "codex exec p < /dev/null",
    "codex exec p </dev/null 2>&1",
    "timeout 900 codex exec -o f p 0</dev/null",
    "printf p | codex exec -",
    "cat prompt.md | codex exec - > out.txt",
    "codex exec - <<'EOF'\nreview it\nEOF",
    "codex exec --help",
    "codex e -h",
    "codex --version",
    "bash -c 'codex exec p' < /dev/null",
    "printf p | bash -c 'codex exec -'",
    "ssh host 'codex exec p' < /dev/null",
    "(codex exec p)",
    "{ codex exec p; }",
    "codex --help",
    "codex login",
    "grep -n 'codex exec' notes.md",
    "git commit -m 'run codex exec later'",
]


@pytest.mark.parametrize("command", REFUSED)
def test_codex_exec_without_stdin_is_refused(command: str) -> None:
    assert find_codex_stdin_refusal(command) is not None
    assert may_need_guard(list_guard_globs(), command), "the shell gate must start the guard for it"


@pytest.mark.parametrize("command", ALLOWED)
def test_codex_exec_with_stdin_and_other_commands_pass(command: str) -> None:
    assert find_codex_stdin_refusal(command) is None


def test_the_hook_denies_it_with_the_fix(tmp_path: Path) -> None:
    conn = connect(tmp_path / "b.db")
    payload: dict[str, object] = {
        "session_id": "c",
        "cwd": "/w",
        "tool_name": "Bash",
        "tool_input": {"command": 'codex exec "p"'},
    }

    decision = json.loads(handle_pre_tool_use(conn, payload, Config()))["hookSpecificOutput"]

    assert decision["permissionDecision"] == "deny"
    assert "< /dev/null" in decision["permissionDecisionReason"]


def test_the_macs_shell_gate_starts_the_hook(tmp_path: Path) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": 'codex exec -o f "p"'}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert "started" in done.stdout


@pytest.mark.parametrize("command", ["echo codex", "codex login status", "grep -n 'codex' notes.md"])
def test_the_gate_leaves_other_codex_mentions_alone(command: str) -> None:
    assert not may_need_guard(list_guard_globs(), command)


@pytest.mark.parametrize("tail", ["pkill -f worker", "kubectl apply -f prod.yaml"])
def test_an_arithmetic_shift_does_not_hide_the_lines_after_it(tail: str) -> None:
    from bridge.hooks import find_unnamed_cluster_refusal

    command = f"x=$((mask<<1))\n{tail}"

    assert find_kill_by_name_refusal(command) or find_unnamed_cluster_refusal(command)
