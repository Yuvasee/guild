import json
import os
import subprocess
from pathlib import Path

import pytest

from bridge.config import Config
from bridge.db import connect
from bridge.hooks import (
    find_hidden_exit_code_note,
    find_lost_status_read_note,
    find_lost_status_script_note,
    handle_pre_tool_use,
)
from bridge.install import convert_event_to_command, list_guard_globs

NOTED = [
    ("pre-commit run --all-files | tail -20", "pre-commit"),
    ("uv run pytest -q tests/x.py 2>&1 | tail -3", "pytest"),
    ("cd app && python -m pytest | grep FAILED", "pytest"),
    ("ruff check src | head", "ruff"),
    ("git commit -m 'x' 2>&1 | tail -2", "git commit"),
    ("npm test | tail", "npm test"),
    ("pnpm run lint | grep error", "pnpm lint"),
    ("go test ./... | tee out.txt", "go test"),
    ("uvx pyright | tail -1", "pyright"),
    ("set +o pipefail; pytest | tail", "pytest"),
    ("set -u; echo -o pipefail; pytest | tail", "pytest"),
    ("set +uo pipefail; pytest | tail", "pytest"),
    ("pytest tests/test_pipefail.py | tail", "pytest"),
    ("uv run --project . pytest | tail", "pytest"),
    ("uv run --python 3.12 pytest | tail", "pytest"),
    ("git -C app commit -m test | tail", "git commit"),
    ("(uv run pytest -q) 2>&1 | tail -20", "pytest"),
]
QUIET = [
    "set -o pipefail; uv run pytest -q | tail -3",
    "set -uo pipefail; pytest | tail",
    "set -ueo pipefail; pytest | tail",
    "set -oe pipefail; pytest | tail",
    "set -eu -o pipefail; pytest | tail",
    "set -o errexit -o pipefail; pytest | tail",
    "uv run pytest -q | tail -3; echo ${PIPESTATUS[0]}",
    "uv run pytest -q",
    "git log --oneline | head",
    "cat pytest.ini | grep addopts",
    "grep -rn pytest docs | head",
    "echo 'pytest | tail'",
    "pytest | tail; rc=${pipestatus[1]}; exit $rc",
    "setopt pipefail; ruff check | head",
]


@pytest.mark.parametrize(("command", "checker"), NOTED)
def test_a_checker_piped_into_a_filter_gets_a_note(command: str, checker: str) -> None:
    note = find_hidden_exit_code_note(command)
    assert note is not None and note.startswith(f"bridge: {checker}'s exit code is lost")


@pytest.mark.parametrize("command", QUIET)
def test_kept_exit_codes_and_other_pipes_get_none(command: str) -> None:
    assert find_hidden_exit_code_note(command) is None


def test_the_hook_adds_the_note_and_never_refuses(tmp_path: Path) -> None:
    payload: dict[str, object] = {
        "session_id": "c",
        "cwd": "/w",
        "tool_name": "Bash",
        "tool_input": {"command": "pre-commit run | tail"},
    }

    out = json.loads(handle_pre_tool_use(connect(tmp_path / "b.db"), payload, Config()))["hookSpecificOutput"]

    assert "permissionDecision" not in out
    assert "PIPESTATUS" in out["additionalContext"]


@pytest.mark.parametrize("command", [c for c, _ in NOTED])
def test_the_macs_shell_gate_starts_the_hook_for_it(tmp_path: Path, command: str) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"


LOST_STATUS_READ = [
    'python script.py --check 2>&1 | tee before.log; echo "exit=$?"',
    "npx tsc --noEmit 2>&1 | tail -3; echo tsc=$?",
    "cmd | head -5; rc=$?; exit $rc",
    "./run.sh |& tee out.log\nif [ $? -ne 0 ]; then echo failed; fi",
    "(make build 2>&1 | tail -2); echo ${?}",
]
STATUS_KEPT = [
    "set -o pipefail; python s.py 2>&1 | tee b.log; echo $?",
    "python s.py 2>&1 | tee b.log; echo ${PIPESTATUS[0]}",
    "python s.py > b.log 2>&1; echo exit=$?",
    "ls | head -3; python s.py; echo $?",
    "echo 'a | tail; echo $?'",
    "python s.py | cat; echo done $?",
    "ps aux | grep -q foo; echo $?",
]


@pytest.mark.parametrize("command", LOST_STATUS_READ)
def test_a_status_read_right_after_a_pipe_into_a_filter_gets_a_note(command: str) -> None:
    note = find_lost_status_read_note(command)
    assert note is not None and "PIPESTATUS" in note


@pytest.mark.parametrize("command", STATUS_KEPT)
def test_a_kept_or_unrelated_status_read_gets_no_note(command: str) -> None:
    assert find_lost_status_read_note(command) is None


def test_the_status_note_shows_every_time_not_once_per_session(tmp_path: Path) -> None:
    conn = connect(tmp_path / "b.db")
    payload: dict[str, object] = {
        "session_id": "c",
        "tool_name": "Bash",
        "tool_input": {"command": "python s.py 2>&1 | tee b.log; echo $?"},
    }

    first = handle_pre_tool_use(conn, payload, Config())
    second = handle_pre_tool_use(conn, payload, Config())

    assert first == second != ""
    assert "permissionDecision" not in json.loads(first)["hookSpecificOutput"]


def test_a_checker_pipe_with_a_status_read_gets_one_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A busy machine, such as one running this suite, gets a second note about its load.
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    payload: dict[str, object] = {
        "session_id": "c",
        "tool_name": "Bash",
        "tool_input": {"command": "pytest 2>&1 | tail -3; echo $?"},
    }

    out = json.loads(handle_pre_tool_use(connect(tmp_path / "b.db"), payload, Config()))["hookSpecificOutput"]

    assert out["additionalContext"].count("bridge:") == 1


@pytest.mark.parametrize(
    ("script", "noted"),
    [
        ("#!/bin/bash\npython check.py 2>&1 | tee out.log\n", True),
        ("#!/bin/bash\npython check.py |& tail -3\n", True),
        ("#!/bin/bash\nset -euo pipefail\npython check.py 2>&1 | tee out.log\n", False),
        ("#!/bin/bash\nset -uo pipefail\npython check.py 2>&1 | tee out.log\n", False),
        ("#!/bin/bash\npython check.py 2>&1 | tee out.log\necho ${PIPESTATUS[0]}\n", False),
        ("#!/bin/bash\nsysctl -n vm.loadavg | awk '{print $2}'\n", False),
        ("#!/bin/bash\ngrep x file | head -1\n", False),
        ("#!/bin/bash\npython check.py > out.log 2>&1\n", False),
    ],
)
@pytest.mark.parametrize("launch", ["bash {}", "sh {}", "zsh -e {}", "./{}"])
def test_a_script_run_is_read_for_a_captured_pipe_without_pipefail(
    tmp_path: Path, script: str, noted: bool, launch: str
) -> None:
    (tmp_path / "evidence.sh").write_text(script)

    note = find_lost_status_script_note(launch.format("evidence.sh"), str(tmp_path))

    assert (note is not None) is noted
    if note:
        assert "evidence.sh" in note and "set -o pipefail" in note


def test_a_missing_or_huge_script_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "big.sh").write_text("x\n" * 100_000 + "python a 2>&1 | tee b\n")

    assert find_lost_status_script_note("bash nothere.sh", str(tmp_path)) is None
    assert find_lost_status_script_note("bash big.sh", str(tmp_path)) is None
    assert find_lost_status_script_note("bash", str(tmp_path)) is None
    os.mkfifo(tmp_path / "pipe.sh")
    assert find_lost_status_script_note("bash pipe.sh", str(tmp_path)) is None


def test_the_hook_reads_the_script_its_command_runs(tmp_path: Path) -> None:
    (tmp_path / "evidence.sh").write_text("python check.py 2>&1 | tee out.log\n")
    payload: dict[str, object] = {
        "session_id": "c",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "bash evidence.sh"},
    }

    out = json.loads(handle_pre_tool_use(connect(tmp_path / "b.db"), payload, Config()))["hookSpecificOutput"]

    assert "evidence.sh" in out["additionalContext"] and "permissionDecision" not in out


@pytest.mark.parametrize("command", ["bash evidence.sh", "x | tail; echo $?", "x | tail; echo ${?}"])
def test_the_macs_shell_gate_starts_the_hook_for_a_status_note(tmp_path: Path, command: str) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"


def test_the_hosts_gate_has_the_status_read_glob_but_not_the_script_glob() -> None:
    globs = list_guard_globs()

    assert {"*|*$[?]*", "*|*${?}*"} <= set(globs)
    assert "*.sh*" not in globs
