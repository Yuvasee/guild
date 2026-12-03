import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bridge.review_post import SEND_TOOL, build_send_command
from bridge.send_gate import APPROVED_ENV, ONCE_ENV, decide_call, map_call_to_digest

APPROVED = map_call_to_digest(SEND_TOOL, {"channel_id": "C0123456789", "message": "the page"})


def test_only_the_approved_channel_and_text_go_through_and_only_once(tmp_path: Path) -> None:
    once = str(tmp_path / "sent")

    def decide(tool_input: object, tool: str = SEND_TOOL) -> tuple[str, str]:
        return decide_call(tool, tool_input, APPROVED, once)

    assert decide({"channel_id": "C0123456780", "message": "the page"})[0] == "deny"
    assert decide({"channel_id": "C0123456789", "message": "the page!"})[0] == "deny"
    assert decide({"channel_id": "C0123456789", "message": "the page", "thread_ts": "1.2"})[0] == "deny"
    assert decide({"channel_id": "C0123456789", "message": "the page"}, "another_tool")[0] == "deny"
    assert not Path(once).exists(), "a refused call leaves the one send free"
    assert decide({"message": "the page", "channel_id": "C0123456789"})[0] == "allow"
    assert decide({"channel_id": "C0123456789", "message": "the page"}) == ("deny", "this call was already made once")


def run_gate(tool_input: object, env: dict[str, str]) -> dict[str, str]:
    done = subprocess.run(
        [sys.executable, "-m", "bridge.send_gate"],
        input=json.dumps({"tool_name": SEND_TOOL, "tool_input": tool_input}),
        capture_output=True,
        text=True,
        env={**{k: v for k, v in os.environ.items() if k not in (APPROVED_ENV, ONCE_ENV)}, **env},
        timeout=30,
        check=True,
    )
    return json.loads(done.stdout)["hookSpecificOutput"]


def test_the_hook_denies_another_channel_before_the_tool_runs_and_denies_when_it_cannot_tell(tmp_path: Path) -> None:
    env = {APPROVED_ENV: APPROVED, ONCE_ENV: str(tmp_path / "sent")}

    other = run_gate({"channel_id": "C0123456780", "message": "the page"}, env)
    unset = run_gate({"channel_id": "C0123456789", "message": "the page"}, {})
    approved = run_gate({"channel_id": "C0123456789", "message": "the page"}, env)

    assert (other["permissionDecision"], other["permissionDecisionReason"]) == (
        "deny",
        "not the call that was approved",
    )
    assert unset["permissionDecision"] == "deny" and "the send gate failed" in unset["permissionDecisionReason"]
    assert approved["permissionDecision"] == "allow"


def test_the_send_tool_is_not_pre_allowed_so_only_the_gate_lets_it_run() -> None:
    command = build_send_command(SEND_TOOL, {"channel_id": "C0123456789", "message": "the page"})
    settings = json.loads(command[command.index("--settings") + 1])
    [entry] = settings["hooks"]["PreToolUse"]

    assert "--allowedTools" not in command
    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--setting-sources") + 1] == ""
    assert entry["matcher"] == SEND_TOOL and entry["hooks"][0]["command"].endswith(" -m bridge.send_gate")
    assert "disableAllHooks" not in settings


def test_a_test_cannot_start_the_real_claude_whose_connectors_act_as_the_owner() -> None:
    from conftest import REAL_CLAUDE

    if REAL_CLAUDE is None:
        pytest.skip("no claude on this machine's PATH")
    with pytest.raises(RuntimeError, match="stub it"):
        subprocess.run([REAL_CLAUDE, "--version"], capture_output=True, timeout=30, check=False)
