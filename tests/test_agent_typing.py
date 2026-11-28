import json
import sqlite3
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from test_typing import FakeClaudeBox

from bridge.agent_typing import map_text_to_hash
from bridge.config import Config, db_path
from bridge.db import connect, transaction
from bridge.hooks import list_agent_typing, record_typing_that_ran
from bridge.install import convert_event_to_command
from bridge.tabinput import type_when_idle


@pytest.mark.parametrize(
    ("command", "typed"),
    [
        ("agtermctl session type --target abc 'Restarted fresh.'$'\\r'", [("abc", None, "Restarted fresh.\r")]),
        ('agtermctl session type "hi" --target "$AGTERM_SESSION_ID"', [("own", None, "hi")]),
        ('agtermctl session type --target="$sid" hi', [(None, None, "hi")]),
        ("agtermctl session type --target abc --pane-id P2 hi", [("abc", "P2", "hi")]),
        ("agtermctl session type --target abc --pane right hi", []),
        ("agtermctl session type --target abc '<b>hi</b>' > /dev/null", [("abc", None, "<b>hi</b>")]),
        ("echo x | agtermctl session type --stdin --target abc", []),
        ("agtermctl session text --target abc", []),
        ("tmux send-keys -t w:1 'Reply with ok.' Enter", []),
        (
            "cd /x && agtermctl session type --target a one; agtermctl session type --target b two",
            [("a", None, "one"), ("b", None, "two")],
        ),
        ("git status", []),
    ],
)
def test_the_hook_reads_what_an_agent_types_into_a_tab(
    command: str, typed: list[tuple[str | None, str | None, str]]
) -> None:
    assert list_agent_typing(command, "own") == typed


def add_live_pane(conn: sqlite3.Connection, pane: str, session: str, conversation_id: str) -> None:
    with transaction(conn):
        conn.execute("INSERT INTO surfaces (surface, agterm_session, updated_at) VALUES (?, ?, 0)", (pane, session))
        conn.execute(
            "INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, status, first_seen_at, "
            "last_observed_at) VALUES (?, 1, 1, ?, ?, 'idle', 0, 0)",
            (f"i-{pane}", conversation_id, pane),
        )


def recorded(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [tuple(r) for r in conn.execute("SELECT conversation_id, text_hash FROM agent_typing ORDER BY id")]


def _ran(command: str, **response: object) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "tool_response": {"stdout": "", **response}}


def test_typing_that_ran_is_recorded_for_the_conversation_live_in_that_tab(tmp_path: Path) -> None:
    conn = connect(tmp_path / "b.db")
    add_live_pane(conn, "P1", "abc", "c1")
    add_live_pane(conn, "P2", "two", "c2")
    add_live_pane(conn, "P3", "two", "c3")
    env = {"AGTERM_SESSION_ID": "abc"}
    record_typing_that_ran(conn, _ran("agtermctl session type --target abc $'Restarted fresh.\\r'"), env)
    record_typing_that_ran(conn, _ran('agtermctl session type "hi" --target "$AGTERM_SESSION_ID"'), env)
    record_typing_that_ran(conn, _ran("agtermctl session type --target abc stopped", interrupted=True), env)
    record_typing_that_ran(conn, _ran("agtermctl session type --target two either"), env)
    record_typing_that_ran(conn, _ran("agtermctl session type --target two --pane-id P3 named"), env)
    record_typing_that_ran(conn, _ran("agtermctl session type --target gone lost"), env)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    record_typing_that_ran(conn, _ran("agtermctl session type --target abc $'\\r'"), env)
    conn.set_trace_callback(None)
    assert not any(st.startswith("BEGIN") for st in statements), "a bare Enter takes no write lock"
    assert recorded(conn) == [
        ("c1", map_text_to_hash("Restarted fresh.")),
        ("c1", map_text_to_hash("hi")),
        ("c3", map_text_to_hash("named")),
    ], "an interrupted command, a tab with two live panes, a tab with none and a bare Enter record nothing"


def test_the_post_tool_gate_sends_typing_to_python_whatever_the_hint_says(tmp_path: Path) -> None:
    called = tmp_path / "called"
    hook = tmp_path / "hook"
    hook.write_text(f"#!/bin/sh\ncat >> {called}\n")
    hook.chmod(0o755)
    (tmp_path / "hints").mkdir()
    (tmp_path / "hints" / "7").write_text("99999999999\n")
    gate = convert_event_to_command(str(hook), "PostToolUse")
    env = {"BRIDGE_STATE_DIR": str(tmp_path), "CLAUDE_PID": "7", "PATH": "/usr/bin:/bin"}
    for command in ("ls", "agtermctl session type --target abc hi"):
        payload = json.dumps(_ran(command))
        done = subprocess.run(["/bin/sh", "-c", gate], input=payload, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    assert json.loads(called.read_text())["tool_input"]["command"] == "agtermctl session type --target abc hi"


def _deliver(tmp_path: Path, text: str, fake: FakeClaudeBox | None = None) -> str:
    with (
        mock.patch("bridge.tabinput.run_agterm", (fake or FakeClaudeBox()).run),
        mock.patch("bridge.tabinput.state_dir", lambda: tmp_path),
        mock.patch("bridge.tabinput.is_claude_vim", lambda: False),
    ):
        return type_when_idle(Config(), "S", "P", text, lambda: True, wait_s=5)


def test_bridge_records_each_delivery_once_and_not_its_mail(tmp_path: Path) -> None:
    conn = connect(db_path())
    add_live_pane(conn, "P", "S", "c1")
    assert _deliver(tmp_path, "Guild: you are bea", FakeClaudeBox(dropped_enters=1)) == "typed"
    assert _deliver(tmp_path, "[bridge] Peer messages: hi") == "typed"
    assert recorded(conn) == [("c1", map_text_to_hash("Guild: you are bea"))], "Enter pressed twice, one record"


def test_a_recording_that_fails_never_holds_a_delivery_up(tmp_path: Path) -> None:
    logged: list[str] = []

    def log(context: str, detail: str) -> None:
        logged.append(detail)

    with (
        mock.patch("bridge.agent_typing.connect", side_effect=PermissionError("read-only")),
        mock.patch("bridge.agent_typing.log_error", log),
    ):
        assert _deliver(tmp_path, "Guild: you are bea") == "typed"
    assert logged == ["not recorded for S: read-only"]
