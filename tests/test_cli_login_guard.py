import json
import sqlite3
import subprocess
from collections.abc import Generator
from pathlib import Path

import pytest

from bridge.config import Config
from bridge.db import connect
from bridge.gbridge import may_need_guard
from bridge.guard import make_host_repo_reader
from bridge.hooks import find_cli_login_refusal, handle_pre_tool_use
from bridge.install import convert_event_to_command, list_guard_globs

CONFIG = Config(assistant_handle="aide")

REFUSED = [
    "auth0 domains list",
    "/opt/homebrew/bin/auth0 apps list --json",
    "cd /w && auth0 tenants list",
    "env A=1 auth0 domains list",
    "A=1 timeout 30 auth0 logs tail",
    "bash -c 'auth0 domains list'",
    "echo start; auth0 login",
    "auth0 domains list | head -5",
    "gh auth login",
    "gh auth login --web -h github.com",
    "aws sso login --profile dev",
    "aws --profile dev sso login",
    "gcloud auth login",
    "az login --use-device-code",
    "vercel login",
    "npm login",
    "cd web && npm login --scope=@acme",
]
ALLOWED = [
    "grep auth0 notes.md",
    "cat ~/.config/auth0/config.json",
    "echo 'auth0 domains list'",
    "git commit -m 'refuse auth0 and gh auth login'",
    "auth0 --help",
    "gh auth login --help",
    "gh auth status",
    "aws sso logout",
    "aws s3 ls",
    "gcloud auth list",
    "az account show",
    "npm install",
]


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[sqlite3.Connection]:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    c = connect(tmp_path / "bridge.db")
    for surface, handle in (("lead", "boris"), ("wrk", "w1"), ("aide", "aide")):
        c.execute(
            "INSERT INTO surfaces (surface, agterm_session, handle, updated_at) VALUES (?, ?, ?, 0)",
            (surface, f"TAB-{surface}", handle),
        )
        c.execute(
            "INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, status, first_seen_at, "
            "last_observed_at, last_activity_at) VALUES (?, 1, 0, ?, ?, 'idle', 0, 0, 0)",
            (f"i-{surface}", f"conv-{surface}", surface),
        )
    c.execute(
        "INSERT INTO leads (name, display_name, scope, linear_refs, tint, surface, created_at, domains) "
        "VALUES ('boris', 'Boris', 'scope', '[]', 'blue', 'lead', 0, '[]')"
    )
    c.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('TAB-wrk', 'TAB-lead')")
    c.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('TAB-aide', 'TAB-lead')")
    yield c
    c.close()


def run(conn: sqlite3.Connection, conversation: str, command: str, reader: object = None) -> str:
    payload: dict[str, object] = {
        "session_id": conversation, "cwd": "/w", "tool_name": "Bash", "tool_input": {"command": command},
    }  # fmt: skip
    return handle_pre_tool_use(conn, payload, CONFIG, reader)  # type: ignore[arg-type]


@pytest.mark.parametrize("command", REFUSED)
def test_a_worker_is_refused_a_cli_login(conn: sqlite3.Connection, command: str) -> None:
    decision = json.loads(run(conn, "conv-wrk", command))["hookSpecificOutput"]

    assert decision["permissionDecision"] == "deny"
    assert "can open a login in the owner's browser" in decision["permissionDecisionReason"]
    assert "Ask your lead." in decision["permissionDecisionReason"]


@pytest.mark.parametrize("command", ALLOWED)
def test_a_look_alike_passes(command: str) -> None:
    assert find_cli_login_refusal(command) is None


def test_the_refusal_names_what_was_refused() -> None:
    assert "the auth0 CLI" in (find_cli_login_refusal("auth0 domains list") or "")
    assert "aws sso login" in (find_cli_login_refusal("aws --profile dev sso login") or "")


@pytest.mark.parametrize("conversation", ["conv-lead", "conv-aide", "conv-unknown"])
def test_a_lead_the_assistant_and_an_untracked_session_are_not_refused(
    conn: sqlite3.Connection, conversation: str
) -> None:
    assert run(conn, conversation, "auth0 domains list") == ""


def test_a_host_worker_is_not_refused(conn: sqlite3.Connection) -> None:
    out = run(conn, "conv-wrk", "auth0 domains list", make_host_repo_reader([], ("/home/dev",)))

    assert "auth0" not in out


@pytest.mark.parametrize("command", REFUSED)
def test_the_macs_hook_gate_starts_the_guard_for_it(tmp_path: Path, command: str) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"


def test_a_hosts_gate_does_not_send_a_login_to_the_mac() -> None:
    assert not may_need_guard(list_guard_globs(), "auth0 domains list")
