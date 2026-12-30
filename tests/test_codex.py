import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess, wait_for
from test_leads import Team
from test_typing import _overdue_message_to  # pyright: ignore[reportPrivateUsage]

from bridge.codex import (
    ROLLOUT_TAIL_BYTES,
    CodexTurnEnd,
    map_transcript_to_agent,
    map_transcript_to_codex_home,
    read_turn_end,
)
from bridge.config import Config
from bridge.db import map_ms_to_local_time, now_ms
from bridge.feed import TURN_CUT, deliver_typed, take_oldest_typable, take_ripe_batches
from bridge.install import CODEX_HOOK_EVENTS, convert_event_to_command, install_codex_hooks
from bridge.procinfo import process_start_ms
from bridge.serve import DashboardState
from bridge.turncut import mark_ended_codex_turns_idle


def _rollout(codex_home: Path, thread: str) -> str:
    return str(codex_home / "sessions" / "2026" / "11" / "29" / f"rollout-2026-11-29T09-53-11-{thread}.jsonl")


def _agent(conn: sqlite3.Connection, pid: int) -> str:
    return str(conn.execute("SELECT agent FROM instances WHERE pid = ?", (pid,)).fetchone()[0])


def test_a_rollout_names_codex_and_its_home_and_anything_else_names_nothing(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"

    assert map_transcript_to_codex_home(_rollout(home, "t-1")) == home
    assert map_transcript_to_agent(_rollout(home, "t-1")) == "codex"
    claude = str(tmp_path / ".claude" / "projects" / "-Users-x" / "conv.jsonl")
    assert [map_transcript_to_agent(p) for p in (claude, None, "", str(tmp_path / "rollout-x.jsonl"))] == [None] * 4


def test_a_codex_tabs_hooks_register_it_without_a_session_file_and_keep_it_codex(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    codex, claude = spawn_process(), spawn_process()
    bridge_env.write_session_file(claude, "conv-claude")
    base = {"session_id": "thread-1", "cwd": str(bridge_env.root)}

    started = bridge_env.hook(
        "SessionStart", {**base, "source": "startup", "transcript_path": _rollout(tmp_path / "ch", "thread-1")}, codex
    )
    bridge_env.hook("Stop", base, codex)
    bridge_env.hook("SessionStart", {"session_id": "conv-claude", "source": "startup"}, claude)

    assert started.returncode == 0, started.stderr
    with bridge_env.connect() as conn:
        assert (_agent(conn, codex), _agent(conn, claude)) == ("codex", "claude")
        assert conn.execute("SELECT status FROM instances WHERE pid = ?", (codex,)).fetchone()[0] == "idle"


def _codex_lead(bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path) -> tuple[Team, Path]:
    team = Team(bridge_env, spawn_process)
    home = tmp_path / "codex-home"
    payload = {"session_id": "conv-a", "cwd": str(bridge_env.root), "transcript_path": _rollout(home, "conv-a")}
    bridge_env.hook("Stop", payload, team.a, {"AGTERM_PANE_ID": "PANE-A"})
    team.enroll()
    return team, home


def _codex_log(tmp_path: Path) -> list[str]:
    log = tmp_path / "codex.log"
    return log.read_text().splitlines() if log.exists() else []


def _row(conn: sqlite3.Connection, message_id: int) -> tuple[object, object]:
    return tuple(
        conn.execute(
            "SELECT offered_at IS NOT NULL, typing_started_at FROM message_recipients WHERE message_id = ?",
            (message_id,),
        ).fetchone()
    )


def test_mail_to_an_idle_codex_lead_is_queued_into_its_thread_and_never_typed(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)

    message_id = _overdue_message_to(bridge_env, "alex", team.b)

    queued = _codex_log(tmp_path)
    assert len(queued) == 1
    assert queued[0].startswith(
        f"CODEX_HOME={home} queue --thread conv-a --message [bridge] Peer message #{message_id}"
    )
    log = team.log()
    assert "session type" not in log


def test_a_failed_queue_puts_the_message_back_and_a_busy_codex_lead_gets_none(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    team, _ = _codex_lead(bridge_env, spawn_process, tmp_path)
    message_id = _overdue_message_to(bridge_env, "alex", team.b)
    monkeypatch.setenv("PATH", bridge_env.env["PATH"])
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    config = Config(agtermctl=str(bridge_env.root / "agtermctl"))
    (tmp_path / "codex-fails").touch()

    with bridge_env.connect() as conn:
        failed = deliver_typed(conn, config, message_id, "conv-a")
        after_failure = _row(conn, message_id)
        (tmp_path / "codex-fails").unlink()
        conn.execute("UPDATE instances SET status = 'active' WHERE pid = ?", (team.a,))
        busy = deliver_typed(conn, config, message_id, "conv-a")
        after_busy = _row(conn, message_id)

    assert (failed, after_failure) == ("failed", (0, None))
    assert (busy, after_busy) == ("timeout", (0, None))
    assert len(_codex_log(tmp_path)) == 1
    assert "codex queue: no such thread" in (bridge_env.state_dir / "errors.log").read_text()


def _status(conn: sqlite3.Connection, pid: int) -> str:
    return str(conn.execute("SELECT status FROM instances WHERE pid = ?", (pid,)).fetchone()[0])


def test_a_codex_lead_stopped_by_esc_is_idle_and_gets_its_mail_queued(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    turn = {"session_id": "conv-a", "cwd": str(bridge_env.root), "transcript_path": _rollout(home, "conv-a")}

    bridge_env.hook("UserPromptSubmit", {**turn, "prompt": "run sleep 60"}, team.a)
    with bridge_env.connect() as conn:
        during = _status(conn, team.a)
    bridge_env.hook("Interrupt", {**turn, "turn_id": "turn-1"}, team.a)
    with bridge_env.connect() as conn:
        after = _status(conn, team.a)
    message_id = _overdue_message_to(bridge_env, "alex", team.b)

    assert (during, after) == ("active", "idle")
    assert [line.split(" --message ")[0] for line in _codex_log(tmp_path)] == [
        f"CODEX_HOME={home} queue --thread conv-a"
    ]
    assert f"Peer message #{message_id}" in _codex_log(tmp_path)[0]


def _write_turn_events(rollout: str, *events: tuple[str, int]) -> None:
    path = Path(rollout)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "timestamp": datetime.fromtimestamp(at_ms / 1000, UTC).isoformat().replace("+00:00", "Z"),
                "type": "event_msg",
                "payload": {"type": kind},
            }
        )
        for kind, at_ms in events
    ]
    path.write_text("\n".join(lines) + "\n")


def test_a_codex_lead_whose_stop_hook_was_lost_gets_its_mail_once_its_turn_is_over(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    message_id = _overdue_message_to(bridge_env, "alex", team.b)
    rollout = _rollout(home, "conv-a")
    turn = {"session_id": "conv-a", "cwd": str(bridge_env.root), "transcript_path": rollout}
    bridge_env.hook("UserPromptSubmit", {**turn, "prompt": "check it"}, team.a)
    monkeypatch.setenv("PATH", bridge_env.env["PATH"])
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    (tmp_path / "codex.log").unlink()

    with bridge_env.connect() as conn:
        conn.execute(
            "UPDATE message_recipients SET offered_at = NULL, acked_at = NULL WHERE message_id = ?", (message_id,)
        )
        started = now_ms()
        _write_turn_events(rollout, ("task_started", started))
        mark_ended_codex_turns_idle(conn, Config(), now_ms())
        during = _status(conn, team.a)
        _write_turn_events(
            rollout, ("task_started", started), ("task_complete", started + 1), ("token_count", started + 2)
        )
        with mock.patch("bridge.serve.reconcile"):
            DashboardState(Config())._maybe_reconcile(conn)  # pyright: ignore[reportPrivateUsage]
        after = _status(conn, team.a)
        result = deliver_typed(conn, Config(agtermctl=str(bridge_env.root / "agtermctl")), message_id, "conv-a")

    assert (during, after, result) == ("active", "idle", "typed")
    assert f"Peer message #{message_id}" in _codex_log(tmp_path)[0]


def test_a_turn_end_older_than_the_last_prompt_leaves_the_codex_tab_active(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    rollout = _rollout(home, "conv-a")
    # The prompt's hook can run before Codex writes that the turn started.
    _write_turn_events(rollout, ("task_complete", now_ms()))
    turn = {"session_id": "conv-a", "cwd": str(bridge_env.root), "transcript_path": rollout}
    bridge_env.hook("UserPromptSubmit", {**turn, "prompt": "check it"}, team.a)

    with bridge_env.connect() as conn:
        mark_ended_codex_turns_idle(conn, Config(), now_ms())
        assert _status(conn, team.a) == "active"


def test_a_subagent_that_ends_leaves_its_running_codex_tab_active(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    rollout, child_rollout = _rollout(home, "conv-a"), _rollout(home, "conv-child")
    turn = {"session_id": "conv-a", "cwd": str(bridge_env.root), "transcript_path": rollout}
    bridge_env.hook("UserPromptSubmit", {**turn, "prompt": "check it"}, team.a)
    _write_turn_events(rollout, ("task_started", now_ms()))
    # Codex gives a subagent's hooks the tab's session id with the subagent's own rollout.
    bridge_env.hook("PostToolUse", {**turn, "transcript_path": child_rollout, "tool_name": "Bash"}, team.a)
    _write_turn_events(child_rollout, ("task_complete", now_ms()))

    with bridge_env.connect() as conn:
        mark_ended_codex_turns_idle(conn, Config(), now_ms())
        stored = conn.execute("SELECT transcript_path FROM conversations WHERE conversation_id = 'conv-a'").fetchone()
        assert (_status(conn, team.a), stored[0]) == ("active", rollout)


DISCONNECTED = "stream disconnected before completion: Transport error: network error"


def _write_cut_turn(rollout: str, answered_at: int, ended_at: int, message: str = DISCONNECTED) -> None:
    def entry(kind: str, at_ms: int, payload: dict[str, object]) -> str:
        return json.dumps(
            {"timestamp": datetime.fromtimestamp(at_ms / 1000, UTC).isoformat(), "type": kind, "payload": payload}
        )

    error = {"message": message, "codex_error_info": "other"}
    path = Path(rollout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        entry("token_usage_record", answered_at, {})
        + "\n"
        + entry("event_msg", ended_at, {"type": "task_complete", "last_agent_message": None, "error": error})
        + "\n"
    )


def _cut_messages(conn: sqlite3.Connection) -> list[str]:
    return [
        str(r["body"]) for r in conn.execute("SELECT body FROM messages WHERE post_type = ? ORDER BY id", (TURN_CUT,))
    ]


def _start_turn(bridge_env: BridgeEnv, team: Team, rollout: str) -> None:
    turn = {"session_id": "conv-a", "cwd": str(bridge_env.root), "transcript_path": rollout}
    bridge_env.hook("UserPromptSubmit", {**turn, "prompt": "go on"}, team.a)


def test_a_codex_turn_cut_by_a_lost_stream_is_resumed_once_per_cut(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    rollout = _rollout(home, "conv-a")
    config = Config(assistant_handle="old-b")

    def cut(answered_at: int | None) -> int:
        _start_turn(bridge_env, team, rollout)
        ended_at = now_ms()
        _write_cut_turn(rollout, answered_at or ended_at, ended_at)
        with bridge_env.connect() as conn:
            mark_ended_codex_turns_idle(conn, config, now_ms())
            mark_ended_codex_turns_idle(conn, config, now_ms())
            assert _status(conn, team.a) == "idle"
            return len(_cut_messages(conn))

    first_answer = now_ms()
    assert cut(first_answer) == 1
    with bridge_env.connect() as conn:
        assert _cut_messages(conn)[0].startswith(
            "[bridge] Your last turn was cut by an API error (stream disconnected)"
        )
        assert [tab.handle for _, tab in take_ripe_batches(conn, config, now_ms(), {})] == ["alex"]
    assert cut(None) == 2, "the model answered since the resume: a new cut"
    assert cut(first_answer) == 2, "the resumed turn got no answer: no second resume"
    with bridge_env.connect() as conn:
        alerts = conn.execute("SELECT body FROM messages WHERE body LIKE '%was cut again by%'").fetchall()
    assert len(alerts) == 1 and "bridge types no more resumes" in alerts[0]["body"]


@pytest.mark.parametrize(
    "error",
    [
        "You've hit your usage limit.",
        "stream disconnected before completion: Incomplete response returned, reason: content_filter",
    ],
)
def test_a_codex_turn_ended_by_an_error_a_resume_cannot_fix_is_not_resumed(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path, error: str
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    rollout = _rollout(home, "conv-a")
    _start_turn(bridge_env, team, rollout)
    _write_cut_turn(rollout, now_ms(), now_ms(), error)

    with bridge_env.connect() as conn:
        mark_ended_codex_turns_idle(conn, Config(), now_ms())
        assert (_status(conn, team.a), _cut_messages(conn)) == ("idle", [])


def test_mail_waiting_at_a_cut_codex_tab_and_its_resume_are_typed_as_one_text(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    team, home = _codex_lead(bridge_env, spawn_process, tmp_path)
    message_id = _overdue_message_to(bridge_env, "alex", team.b)
    rollout = _rollout(home, "conv-a")
    _start_turn(bridge_env, team, rollout)
    ended_at = now_ms()
    _write_cut_turn(rollout, ended_at, ended_at)

    with bridge_env.connect() as conn:
        conn.execute(
            "UPDATE message_recipients SET offered_at = NULL, acked_at = NULL WHERE message_id = ?", (message_id,)
        )
        # Found an hour late, as after the computer's sleep: the text gives the cut's own time.
        mark_ended_codex_turns_idle(conn, Config(), now_ms() + 3_600_000)
        assert f" at {map_ms_to_local_time(ended_at, '%H:%M')}. " in _cut_messages(conn)[0]
        resume_id = conn.execute("SELECT id FROM messages WHERE post_type = ?", (TURN_CUT,)).fetchone()[0]
        ripe = take_ripe_batches(conn, Config(), now_ms(), {})
        assert [(m, tab.handle) for m, tab in ripe] == [(message_id, "alex")]
        assert take_oldest_typable(conn, Config(), resume_id, "conv-a") == message_id
        wanted = conn.execute("SELECT typing_wanted_at FROM message_recipients WHERE message_id = ?", (resume_id,))
        assert wanted.fetchone()[0] is not None, "the undelivered alert counts the resume and names the cut"


def test_a_rollouts_turn_end_is_read_only_when_its_last_turn_is_over(tmp_path: Path) -> None:
    rollout = _rollout(tmp_path, "t-1")
    assert read_turn_end(Path(rollout)) is None
    _write_turn_events(rollout, ("task_started", 1_000), ("turn_aborted", 2_000))
    assert read_turn_end(Path(rollout)) == CodexTurnEnd(2_000, False, None)
    with Path(rollout).open("a") as f:
        f.write(json.dumps({"type": "response_item", "payload": {"text": 'grep "task_started" src'}}) + "\n")
        f.write('{"type": "event_msg", "payload": {"type": "task_started"')
    assert read_turn_end(Path(rollout)) == CodexTurnEnd(2_000, False, None)
    with Path(rollout).open("a") as f:
        f.write("\n" + "x" * ROLLOUT_TAIL_BYTES)
    assert read_turn_end(Path(rollout)) is None


def test_a_codex_exec_run_inside_a_codex_tab_leaves_the_tabs_instance_alone(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    tab = spawn_process()
    home = tmp_path / "ch"
    bridge_env.hook(
        "SessionStart",
        {"session_id": "tab-thread", "source": "startup", "transcript_path": _rollout(home, "tab-thread")},
        tab,
    )
    bridge_env.hook("Stop", {"session_id": "tab-thread", "transcript_path": _rollout(home, "tab-thread")}, tab)
    child = {"session_id": "child-thread", "transcript_path": _rollout(home, "child-thread")}
    shell = {"CODEX_THREAD_ID": "tab-thread"}

    for event, extra in (
        ("SessionStart", {"source": "startup"}),
        ("UserPromptSubmit", {"prompt": "x"}),
        ("Stop", {}),
        ("SessionEnd", {"reason": "other"}),
    ):
        assert bridge_env.hook(event, {**child, **extra}, tab, shell).returncode == 0

    with bridge_env.connect() as conn:
        row = conn.execute("SELECT conversation_id, status, ended_at FROM instances WHERE pid = ?", (tab,)).fetchone()
        children = conn.execute("SELECT count(*) FROM conversations WHERE conversation_id = 'child-thread'").fetchone()
    assert tuple(row) == ("tab-thread", "idle", None)
    assert children[0] == 0


def test_a_codex_exec_run_from_a_claude_tab_leaves_the_claude_instance_alone(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    tab = spawn_process()
    bridge_env.write_session_file(tab, "conv-claude")
    bridge_env.hook("UserPromptSubmit", {"session_id": "conv-claude", "prompt": "review this"}, tab)
    child = {"session_id": "child-thread", "transcript_path": _rollout(tmp_path / ".codex", "child-thread")}

    for event, extra in (("SessionStart", {"source": "startup"}), ("Stop", {}), ("SessionEnd", {"reason": "other"})):
        assert bridge_env.hook(event, {**child, **extra}, tab, {"CLAUDECODE": "1"}).returncode == 0

    with bridge_env.connect() as conn:
        row = conn.execute("SELECT conversation_id, agent, status, ended_at FROM instances WHERE pid = ?", (tab,))
        assert tuple(row.fetchone()) == ("conv-claude", "claude", "active", None)


def test_a_codex_tab_pins_its_launcher_to_resume_its_thread(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    launcher = tmp_path / "codex launcher"
    env = {**agterm, "BRIDGE_LAUNCHER": str(launcher)}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", env=env)
    payload = {"session_id": "thread-1", "source": "startup", "transcript_path": _rollout(tmp_path / "ch", "thread-1")}

    bridge_env.hook("SessionStart", payload, pid, env)

    restore = f"session restore '{launcher}' resume thread-1 --target TAB-1"
    assert wait_for(lambda: bridge_env.stub_log.exists() and restore in bridge_env.stub_log.read_text())

    # The pin is stored after agterm is told, so a slow machine reads it a moment later.
    def pinned() -> object:
        with bridge_env.connect() as conn:
            return conn.execute("SELECT restore_command FROM instances WHERE pid = ?", (pid,)).fetchone()[0]

    assert wait_for(lambda: pinned() == f"'{launcher}' resume thread-1"), pinned()


def test_a_launcher_in_a_claude_tabs_environment_does_not_replace_its_resume(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, tmp_path: Path
) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", env=agterm)
    bridge_env.write_session_file(pid, "conv-1")
    bridge_env.hook("UserPromptSubmit", {"session_id": "conv-1", "prompt": "x"}, pid, agterm)
    env = {**bridge_env.env, **agterm, "BRIDGE_LAUNCHER": str(tmp_path / "launcher")}

    done = subprocess.run(
        [str(VENV_BIN / "bridge"), "_pin-restore", f"{pid}@{process_start_ms(pid)}", "conv-1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "--resume conv-1" in bridge_env.stub_log.read_text()
    assert "launcher" not in bridge_env.stub_log.read_text()


def test_codex_hooks_go_into_its_homes_hooks_json_once_beside_other_hooks(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    home.mkdir()
    theirs = {"hooks": [{"type": "command", "command": "/opt/status.sh stop"}]}
    (home / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [theirs]}}))

    install_codex_hooks(home, "/bin/bridge-hook")
    install_codex_hooks(home, "/bin/bridge-hook")

    hooks = json.loads((home / "hooks.json").read_text())["hooks"]
    assert sorted(hooks) == sorted(CODEX_HOOK_EVENTS)
    assert hooks["Stop"][0] == theirs
    ours = {event: [g["hooks"][0]["command"] for g in groups if g != theirs] for event, groups in hooks.items()}
    assert ours == {e: [convert_event_to_command("/bin/bridge-hook", e)] for e in CODEX_HOOK_EVENTS}
    assert all("matcher" not in g for groups in hooks.values() for g in groups)
    timeouts = {event: groups[-1]["hooks"][0]["timeout"] for event, groups in hooks.items()}
    assert timeouts == {e: 3 if e in ("SessionEnd", "Interrupt") else 5 for e in CODEX_HOOK_EVENTS}
