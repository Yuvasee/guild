from pathlib import Path

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_leads import Team
from test_worker_close import Worker
from test_worker_reopen import LEAD, REOPENED

from bridge import cli_guild
from bridge.config import Config, map_toml_to_config
from bridge.leads import ROLE_TEMPLATE

NOTICE = "tool calls in your tab since your last worker: hand the rest to a worker, or say why not."


def _set_limit(bridge_env: BridgeEnv, limit: int) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + f"lead_tool_calls_without_worker = {limit}\n")


def _call_tool(team: Team, pid: int, event: str = "PostToolUse", **extra: str) -> str:
    conv, pane = ("conv-a", "PANE-A") if pid == team.a else ("conv-b", "PANE-B")
    payload = {"session_id": conv, "cwd": str(team.env.root), "tool_name": "Read", **extra}
    done = team.env.hook(event, payload, pid, {"AGTERM_PANE_ID": pane})
    assert done.returncode == 0, done.stderr
    return done.stdout


def _count(bridge_env: BridgeEnv) -> int:
    with bridge_env.connect() as conn:
        return int(conn.execute("SELECT tool_calls_since_worker FROM leads").fetchone()[0])


def _set_count(bridge_env: BridgeEnv, count: int) -> None:
    with bridge_env.connect() as conn:
        conn.execute("UPDATE leads SET tool_calls_since_worker = ?", (count,))


def _notices(bridge_env: BridgeEnv) -> list[tuple[str, str]]:
    with bridge_env.connect() as conn:
        rows = conn.execute(
            "SELECT r.conversation_id, m.body FROM messages m JOIN message_recipients r ON r.message_id = m.id "
            "WHERE m.body LIKE '%tool calls in %' ORDER BY m.id"
        )
        return [(str(r[0]), str(r[1])) for r in rows]


def _team_with_lead_and_assistant(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> Team:
    team = Team(bridge_env, spawn_process)
    assert team.enroll("Alex", "old-a").returncode == 0
    assert bridge_env.cli("handle", "aide", pid=team.b).returncode == 0
    return team


def test_a_lead_and_the_assistant_are_told_once_when_the_count_reaches_the_limit(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    _set_limit(bridge_env, 3)
    team = _team_with_lead_and_assistant(bridge_env, spawn_process)

    first = _call_tool(team, team.a)
    second = _call_tool(team, team.a, "PostToolUseFailure")
    assert _count(bridge_env) == 2 and _notices(bridge_env) == []
    third = _call_tool(team, team.a)
    later = [_call_tool(team, team.a) for _ in range(2)]

    assert NOTICE not in first + second + "".join(later)
    assert f"3 {NOTICE}" in third
    assert _notices(bridge_env) == [
        ("conv-a", f"3 {NOTICE}"),
        ("conv-b", "Alex: 3 tool calls in its tab since its last worker; it was told."),
    ]
    assert _count(bridge_env) == 3


def test_only_a_leads_own_tool_calls_count(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = _team_with_lead_and_assistant(bridge_env, spawn_process)

    team.prompt(team.a, "conv-a", "a prompt is no tool call")
    _call_tool(team, team.a, agent_id="subagent-1")
    _call_tool(team, team.b)
    assert _count(bridge_env) == 0
    _call_tool(team, team.a)

    assert _count(bridge_env) == 1


def test_a_leads_next_tool_call_reaches_python_at_once(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = _team_with_lead_and_assistant(bridge_env, spawn_process)

    _call_tool(team, team.a)
    _call_tool(team, team.b)

    hints = bridge_env.state_dir / "hints"
    lead_due = int((hints / str(team.a)).read_text())
    other_due = int((hints / str(team.b)).read_text())
    assert 0 < lead_due < other_due


def test_a_limit_of_zero_counts_nothing(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    _set_limit(bridge_env, 0)
    team = _team_with_lead_and_assistant(bridge_env, spawn_process)

    _call_tool(team, team.a)

    assert _count(bridge_env) == 0 and _notices(bridge_env) == []


def test_the_limit_is_60_by_default() -> None:
    assert Config().lead_tool_calls_without_worker == 60
    assert map_toml_to_config({"lead_tool_calls_without_worker": 5}).lead_tool_calls_without_worker == 5


@pytest.mark.parametrize(("exit_code", "count_after"), [(0, 0), (1, 7)])
def test_a_started_worker_resets_the_count(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    count_after: int,
) -> None:
    team = _team_with_lead_and_assistant(bridge_env, spawn_process)
    _set_count(bridge_env, 7)
    for key, value in {**bridge_env.env, "CLAUDE_PID": str(team.a), "AGTERM_SESSION_ID": "TAB-A"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli_guild, "start_worker_tab", lambda *_args: "TAB-W")  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(cli_guild, "_await_worker_start", lambda *_args: exit_code)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]

    argv = [
        "worker",
        "Fix export",
        "--cwd",
        str(bridge_env.root),
        "--prompt",
        "Fix the thing in the export",
        "--model",
        "sonnet",
    ]

    assert cli_guild.main(argv) == exit_code
    assert _count(bridge_env) == count_after


def test_a_reopened_worker_resets_the_count(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    worker = Worker(bridge_env, spawn_process)
    assert worker.team.enroll("Alex", "old-a").returncode == 0
    assert worker.close().returncode == 0
    (bridge_env.sessions_dir / f"{worker.team.b}.json").unlink()
    with bridge_env.connect() as conn:
        conn.execute("UPDATE instances SET ended_at = 1 WHERE conversation_id = 'conv-b'")
    worker.write_tabs(LEAD, REOPENED)
    _set_count(bridge_env, 7)

    done = worker.guild("worker", "reopen", "Task one")

    assert done.returncode == 0, done.stderr
    assert _count(bridge_env) == 0


def test_the_lead_role_says_to_delegate_first() -> None:
    assert "- Delegate first: a deliverable or multi-step investigation goes to a worker" in ROLE_TEMPLATE
    assert "in your tab only coordination, short checks, reviews, replies{heavy_work}." in ROLE_TEMPLATE
