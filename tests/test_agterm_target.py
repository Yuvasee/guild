import json
import subprocess
from pathlib import Path

import pytest

from bridge.config import Config
from bridge.db import connect
from bridge.hooks import find_untargeted_agterm_refusal, handle_pre_tool_use
from bridge.install import convert_event_to_command

REFUSED = [
    # A worker's own call that renamed the assistant's tab instead of its own.
    'cd /w; bridge focus "x" >/dev/null 2>&1; agtermctl session rename "O ark-share" >/dev/null 2>&1',
    'agtermctl session rename "O restyle-voice" 2>&1 | tail -1',
    "agtermctl session close",
    "agtermctl session type $'./deploy.sh\\n' --pane scratch",
    'agtermctl session tint red --on icon,name --socket "$AGTERM_SOCKET"',
    "env -u AGTERM_PANE agtermctl session context 'about this'",
    "bash -c 'agtermctl session rename x'",
]
ALLOWED = [
    'agtermctl session rename "O ark-share" --target "$AGTERM_SESSION_ID" --socket "$AGTERM_SOCKET"',
    "agtermctl session rename x --target=09CE8FBB",
    "agtermctl session rename --help",
    "agtermctl session new --parent P --no-select --name x --json",
    "agtermctl session text",
    "agtermctl tree --json",
    "grep -n 'agtermctl session rename' notes.md",
    "cat <<'EOF'\nagtermctl session rename x\nEOF",
]


@pytest.mark.parametrize("command", REFUSED)
def test_an_agterm_tab_write_without_a_target_is_refused(command: str) -> None:
    assert find_untargeted_agterm_refusal(command) is not None


@pytest.mark.parametrize("command", ALLOWED)
def test_a_targeted_write_a_read_and_a_mention_pass(command: str) -> None:
    assert find_untargeted_agterm_refusal(command) is None


def test_the_hook_denies_it_with_the_fix(tmp_path: Path) -> None:
    conn = connect(tmp_path / "b.db")
    payload: dict[str, object] = {
        "session_id": "c",
        "cwd": "/w",
        "tool_name": "Bash",
        "tool_input": {"command": 'agtermctl session rename "O ark-share"'},
    }

    decision = json.loads(handle_pre_tool_use(conn, payload, Config()))["hookSpecificOutput"]

    assert decision["permissionDecision"] == "deny"
    assert '--target "$AGTERM_SESSION_ID"' in decision["permissionDecisionReason"]


def test_the_macs_shell_gate_starts_the_hook_without_a_claim(tmp_path: Path) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "agtermctl session rename x"}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"


@pytest.mark.parametrize(
    ("output", "started"),
    [
        ("plain output", False),
        ("<!-- sandbox-logins -->\npw-invented", True),
        ("Warning: truncated output (original token count: 50284)\nTotal output lines: 9", True),
    ],
)
def test_a_pending_hint_does_not_skip_the_hook_for_a_result_with_sandbox_logins(
    tmp_path: Path, output: str, started: bool
) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    (tmp_path / "hints").mkdir()
    (tmp_path / "hints" / "7").write_text(f"{2**40}\n")
    payload = json.dumps({"tool_name": "Bash", "tool_response": {"stdout": output}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PostToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "CLAUDE_PID": "7", "PATH": "/usr/bin:/bin"},
    )

    assert (done.stdout.strip() == "started") is started
