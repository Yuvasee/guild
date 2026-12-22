import json
import re
import shlex
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess, assert_given_at_next_turn
from test_leads import Team

from bridge import cli_guild
from bridge.cli_guild import build_worker_claude_command, list_project_mcp_servers, map_cwd_to_worker_settings
from bridge.config import load_config
from bridge.host_workers import HostWorker
from bridge.leads import ROLE_TEMPLATE
from bridge.restore import build_restore_command
from bridge.serve import DashboardState
from bridge.workers import TabSession, map_host_tab_to_closed_records, map_resume_command_to_host_resume

BROWSER_RULE = (
    "No browser use (Claude in Chrome, Playwright) unless the task says so, and then only in a hidden tab group"
)
SKILL = Path(__file__).resolve().parents[1] / "agent" / "skills" / "bridge" / "SKILL.md"


def _worker_argv(name: str, cwd: Path, model: str = "opus") -> list[str]:
    return [str(VENV_BIN / "guild"), "worker", name, "--cwd", str(cwd), "--prompt", "Fix the thing", "--model", model]


def _read_settings_arg(argv: list[str]) -> dict[str, Any]:
    return json.loads(Path(argv[argv.index("--settings") + 1]).read_text())


def _write_mcp(directory: Path, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    servers = {name: {"command": "true"} for name in names}
    (directory / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))


def test_project_servers_are_read_from_the_start_directory_and_every_one_above(tmp_path: Path) -> None:
    _write_mcp(tmp_path / "org", "linear-server", "context7")
    _write_mcp(tmp_path / "org" / "repo" / "worktree", "repo-db")
    (tmp_path / "org" / "repo" / ".mcp.json").write_text("not json")

    assert list_project_mcp_servers(tmp_path / "org" / "repo" / "worktree") == ["context7", "linear-server", "repo-db"]


def test_project_servers_behind_a_symlinked_start_directory_are_found(tmp_path: Path) -> None:
    _write_mcp(tmp_path / "real", "repo-db")
    (tmp_path / "link").symlink_to(tmp_path / "real")

    assert list_project_mcp_servers(tmp_path / "link" / "sub") == ["repo-db"]


def test_worker_settings_reject_project_servers_and_turn_playwright_off(tmp_path: Path) -> None:
    _write_mcp(tmp_path, "linear-server")

    settings = json.loads(map_cwd_to_worker_settings(tmp_path))

    assert settings == {
        "enabledPlugins": {"playwright@claude-plugins-official": False},
        "disabledMcpjsonServers": ["linear-server"],
    }


def test_worker_settings_without_project_servers_reject_nothing(tmp_path: Path) -> None:
    assert "disabledMcpjsonServers" not in json.loads(map_cwd_to_worker_settings(tmp_path))


def _write_claude_settings(directory: Path, name: str, settings: dict[str, Any]) -> None:
    (directory / ".claude").mkdir(parents=True, exist_ok=True)
    (directory / ".claude" / name).write_text(json.dumps(settings))


def test_a_worker_below_a_project_gets_its_skill_switches_and_denied_tools_but_nothing_it_allows(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    _write_claude_settings(
        project,
        "settings.json",
        {"skillOverrides": {"trainer": "off", "br": "on"}, "permissions": {"deny": ["Artifact"], "allow": ["Bash"]}},
    )
    _write_claude_settings(
        project,
        "settings.local.json",
        {"skillOverrides": {"br": "off"}, "permissions": {"deny": ["Artifact", "Workflow"], "allow": ["Edit"]}},
    )
    worktree = project / "_wt" / "fix"
    worktree.mkdir(parents=True)

    settings = json.loads(map_cwd_to_worker_settings(worktree))

    assert settings["skillOverrides"] == {"trainer": "off", "br": "off"}
    assert settings["permissions"] == {"deny": ["Artifact", "Workflow"]}


def test_a_worker_behind_a_symlink_gets_the_settings_above_the_real_directory(tmp_path: Path) -> None:
    _write_claude_settings(tmp_path / "project", "settings.local.json", {"skillOverrides": {"trainer": "off"}})
    (tmp_path / "project" / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "project" / "real")

    assert json.loads(map_cwd_to_worker_settings(tmp_path / "link" / "sub"))["skillOverrides"] == {"trainer": "off"}


def test_worker_settings_without_project_settings_are_unchanged(tmp_path: Path) -> None:
    _write_claude_settings(tmp_path, "settings.json", {"permissions": {"allow": ["Bash"]}, "model": "opus"})

    assert json.loads(map_cwd_to_worker_settings(tmp_path / "sub")) == {
        "enabledPlugins": {"playwright@claude-plugins-official": False}
    }


def test_worker_claude_keeps_claude_ai_connectors_and_has_no_chrome(tmp_path: Path) -> None:
    _write_mcp(tmp_path, "it's-quoted")

    argv = shlex.split(build_worker_claude_command(tmp_path, "Your brief is in x"))

    assert argv[:3] == ["claude", "--dangerously-skip-permissions", "--no-chrome"]
    assert "--strict-mcp-config" not in argv
    assert "--mcp-config" not in argv
    assert _read_settings_arg(argv)["disabledMcpjsonServers"] == ["it's-quoted"]
    assert argv[-1] == "Your brief is in x"


def test_worker_settings_with_many_skill_switches_go_in_a_file_and_the_command_stays_short(tmp_path: Path) -> None:
    skills = {f"skill-{n:02}": "off" for n in range(60)}
    _write_claude_settings(tmp_path, "settings.json", {"skillOverrides": skills})

    command = build_worker_claude_command(tmp_path, "Your brief is in x", "claude-opus-5-5")

    assert len(command.encode()) <= 1024
    argv = shlex.split(command)
    assert argv[argv.index("--settings") + 1].endswith(".json")
    assert _read_settings_arg(argv)["skillOverrides"] == skills
    assert build_worker_claude_command(tmp_path, "Your brief is in x", "claude-opus-5-5") == command


def test_worker_settings_deny_the_configured_mcp_servers(tmp_path: Path) -> None:
    argv = shlex.split(build_worker_claude_command(tmp_path, "x", "", ("claude.ai Gmail", "claude.ai Wispr Flow")))

    assert _read_settings_arg(argv)["deniedMcpServers"] == [
        {"serverName": "claude.ai Gmail"},
        {"serverName": "claude.ai Wispr Flow"},
    ]
    assert "deniedMcpServers" not in _read_settings_arg(shlex.split(build_worker_claude_command(tmp_path, "x")))


def test_worker_settings_deny_tools_outside_any_project_and_merge_with_project_denies(tmp_path: Path) -> None:
    argv = shlex.split(build_worker_claude_command(tmp_path, "x", "", (), ("Artifact", "Workflow")))
    assert _read_settings_arg(argv)["permissions"] == {"deny": ["Artifact", "Workflow"]}

    _write_claude_settings(tmp_path, "settings.json", {"permissions": {"deny": ["Bash(rm:*)", "Artifact"]}})
    argv = shlex.split(build_worker_claude_command(tmp_path, "x", "", (), ("Artifact", "Workflow")))
    assert _read_settings_arg(argv)["permissions"] == {"deny": ["Bash(rm:*)", "Artifact", "Workflow"]}


def test_worker_resume_line_keeps_its_settings_model_and_no_chrome(tmp_path: Path) -> None:
    _write_mcp(tmp_path, "linear-server")
    command = build_worker_claude_command(tmp_path, "Your brief is in x", "claude-haiku-5-5")
    argv = ["/bin/claude", *shlex.split(command)[1:]]

    resumed = shlex.split(build_restore_command(argv, "conv"))

    assert resumed[:3] == ["/bin/claude", "--dangerously-skip-permissions", "--no-chrome"]
    assert resumed[resumed.index("--model") + 1] == "claude-haiku-5-5"
    assert _read_settings_arg(resumed)["disabledMcpjsonServers"] == ["linear-server"]
    assert resumed[-2:] == ["--resume", "conv"]
    assert "Your brief is in x" not in resumed


@pytest.mark.parametrize(
    ("alias", "model", "tab"),
    [
        ("opus", "claude-opus-5-6", "O Task"),
        ("sonnet", "claude-sonnet-5-6", "S Task"),
        ("haiku", "claude-haiku-5-5", "H Task"),
    ],
)
def test_guild_worker_starts_claude_without_chrome_and_its_brief_carries_the_worker_rules(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, alias: str, model: str, tab: str
) -> None:
    team = Team(bridge_env, spawn_process)
    raw = json.loads(bridge_env.stub_tree.read_text())
    raw["result"]["tree"]["workspaces"][0]["sessions"].append({"id": "TAB-W", "name": tab, "status": "active"})
    bridge_env.stub_tree.write_text(json.dumps(raw))
    cwd = bridge_env.root / "repo"
    _write_mcp(cwd, "linear-server")
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")
    bridge_config = Path(bridge_env.env["BRIDGE_CONFIG"])
    bridge_config.write_text('worker_model = "claude-other"\n' + bridge_config.read_text())

    done = subprocess.run(
        _worker_argv("Task", cwd, alias),
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip

    assert done.returncode == 0, done.stderr
    assert f"tab TAB-W: {tab}" in done.stdout
    [launch] = [line for line in bridge_env.stub_log.read_text().splitlines() if line.startswith("session new")]
    assert f"--name {tab} --cwd" in launch
    assert f"--model {model} " in launch and "claude-other" not in launch, "--model wins over config worker_model"
    assert "--no-chrome" in launch
    assert "--strict-mcp-config" not in launch
    settings_path = re.search(r"--settings (\S+\.json)", launch)
    assert settings_path is not None
    assert "disabledMcpjsonServers" in Path(settings_path.group(1)).read_text()
    brief_path = re.search(r"Your brief is in (\S+\.md)", launch)
    assert brief_path is not None
    brief = Path(brief_path.group(1)).read_text()
    assert brief.startswith("# The Guild constitution") and "# Your task\n\nFix the thing\n" in brief
    assert "codex exec ... </dev/null" in brief
    assert (
        "After three review rounds in a row that each found a P1, stop patching and consider rolling back to the "
        "simplest implementation that keeps the gain; this also guards against scope creep. Tell your lead which way "
        "you went and why.\n" in brief
    )
    assert (
        "Before stating a fact about your own past work (merged, deployed, checked, done), read the record (gh for "
        "PRs, guild ask show for asks), not notes or memory.\n" in brief
    )
    assert "screenshots of the changed screens" not in brief, "the review doc checker refuses a UI doc without them"
    assert "Stage files by path; never git add -A or git add ." in brief
    assert (
        "Open a PR as a draft while you work; mark it ready only when the work is complete (review and sandbox runs "
        "start then). Push when a piece of work is complete, not after every small fix.\n" in brief
    )
    assert BROWSER_RULE not in brief, "the launch flags keep the browser off"
    assert "visible Checks list" in brief
    assert "Sizes are in kLOC" in brief


@pytest.mark.parametrize(
    ("status", "where"),
    [("failed", "local"), ("ok", "host"), ("missing", "host")],
)
def test_a_worker_starts_on_this_mac_while_the_hosts_claude_watcher_reads_failed(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, status: str, where: str
) -> None:
    team = Team(bridge_env, spawn_process)
    raw = json.loads(bridge_env.stub_tree.read_text())
    raw["result"]["tree"]["workspaces"][0]["sessions"].append({"id": "TAB-W", "name": "Task", "status": "active"})
    bridge_env.stub_tree.write_text(json.dumps(raw))
    status_file = bridge_env.root / "claude-devbox.json"
    if status != "missing":
        run = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        fields = {"status": status, "last_run_utc": run, "summary": "weekly limit until 07:00"}
        status_file.write_text(json.dumps(fields))
    config_path = Path(bridge_env.env["BRIDGE_CONFIG"])
    config_path.write_text(
        'worker_host = "devbox"\nworker_host_watcher = "Claude · devbox"\n'
        + config_path.read_text()
        + f'[[watchers]]\nname = "Claude · devbox"\npath = "{status_file}"\n'
    )
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")

    done = subprocess.run(
        _worker_argv("Task", bridge_env.root),
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip

    if where == "local":
        assert done.returncode == 0, done.stderr
        assert "starting 'Task' on this Mac: Claude · devbox reads failed: weekly limit until 07:00" in done.stdout
        assert "session new" in bridge_env.stub_log.read_text()
    else:
        assert "'devbox' is not a [[remotes]] name" in done.stderr, "it went for the host"


@pytest.mark.parametrize("model", ["gpt", "claude-opus-5-5"])
def test_a_worker_with_none_of_the_three_models_is_refused_and_told_them(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, model: str | None
) -> None:
    team = Team(bridge_env, spawn_process)
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")
    argv = _worker_argv("Task", bridge_env.root, model or "")

    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)

    assert done.returncode == 2
    assert "--model {opus,sonnet,haiku}" in done.stderr
    assert "choose from opus, sonnet, haiku" in done.stderr
    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text()


@pytest.mark.parametrize(
    ("alias", "model"), [("opus", "claude-opus-5-6"), ("sonnet", "claude-sonnet-5-6"), ("haiku", "claude-haiku-5-5")]
)
def test_a_host_worker_runs_on_the_chosen_model_under_a_prefixed_tab_and_a_bare_name(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch, alias: str, model: str
) -> None:
    team = Team(bridge_env, spawn_process)
    config_path = Path(bridge_env.env["BRIDGE_CONFIG"])
    config_path.write_text(
        f'worker_host = "devbox"\nworker_model = "claude-other"\n'
        f'worker_path_map = {{ "{bridge_env.root}" = "/home/dev/app" }}\n'
        + config_path.read_text()
        + '\n[[remotes]]\nname = "devbox"\nssh = "devbox-alt"\n'
    )
    for key, value in {**bridge_env.env, "CLAUDE_PID": str(team.a), "AGTERM_SESSION_ID": "TAB-A"}.items():
        monkeypatch.setenv(key, value)
    launched: list[HostWorker] = []

    def launch(_conn: object, _config: object, _remote: object, record: HostWorker, _payload: object) -> str:
        launched.append(record)
        return "TAB-W"

    monkeypatch.setattr(cli_guild, "_launch_host_worker", launch)
    monkeypatch.setattr(cli_guild, "_await_host_worker_start", lambda *_args: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]

    argv = ["worker", "Fix export", "--cwd", str(bridge_env.root), "--prompt", "Fix the thing", "--model", alias]

    assert cli_guild.main(argv) == 0

    [record] = launched
    assert record.name == f"{alias[0].upper()} Fix export"
    assert record.worker.startswith("g-fix-export-")
    assert shlex.split(record.model_flags)[:2] == ["--model", model]


def test_deny_adds_its_rules_to_that_worker_only_on_top_of_the_configured_ones(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = Team(bridge_env, spawn_process)
    config_path = Path(bridge_env.env["BRIDGE_CONFIG"])
    config_path.write_text('worker_denied_tools = ["Artifact"]\n' + config_path.read_text())
    for key, value in {**bridge_env.env, "CLAUDE_PID": str(team.a), "AGTERM_SESSION_ID": "TAB-A"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli_guild, "_await_worker_start", lambda *_args: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    argv = ["worker", "Check claims", "--cwd", str(bridge_env.root), "--prompt", "Fix the thing", "--model", "opus"]

    assert cli_guild.main([*argv, "--deny", "Agent", "--deny", "Bash(pytest:*)"]) == 0
    assert cli_guild.main(argv) == 0

    launches = [line for line in bridge_env.stub_log.read_text().splitlines() if line.startswith("session new")]
    settings = [re.findall(r"--settings (\S+\.json)", launch) for launch in launches]
    denies = [json.loads(Path(path).read_text())["permissions"] for [path] in settings]
    assert denies == [{"deny": ["Artifact", "Agent", "Bash(pytest:*)"]}, {"deny": ["Artifact"]}]


def test_a_host_workers_deny_rules_are_claude_flags_its_resume_line_keeps(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = Team(bridge_env, spawn_process)
    config_path = Path(bridge_env.env["BRIDGE_CONFIG"])
    config_path.write_text(
        f'worker_host = "devbox"\nworker_path_map = {{ "{bridge_env.root}" = "/home/dev/app" }}\n'
        + config_path.read_text()
        + '\n[[remotes]]\nname = "devbox"\nssh = "devbox-alt"\n'
    )
    for key, value in {**bridge_env.env, "CLAUDE_PID": str(team.a), "AGTERM_SESSION_ID": "TAB-A"}.items():
        monkeypatch.setenv(key, value)
    launched: list[HostWorker] = []

    def launch(_conn: object, _config: object, _remote: object, record: HostWorker, _payload: object) -> str:
        launched.append(record)
        return "TAB-W"

    monkeypatch.setattr(cli_guild, "_launch_host_worker", launch)
    monkeypatch.setattr(cli_guild, "_await_host_worker_start", lambda *_args: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    argv = ["worker", "Fix export", "--cwd", str(bridge_env.root), "--prompt", "Fix the thing", "--model", "opus"]

    assert cli_guild.main([*argv, "--deny", "Agent", "--deny", "Bash(uv run pytest:*)"]) == 0

    [record] = launched
    record = replace(record, remote_worktree=f"/home/dev/.local/state/gbridge/worktrees/{record.worker}")
    record = replace(record, remote_checkout="/home/dev/app", remote_cwd=record.remote_worktree)
    [closed] = map_host_tab_to_closed_records(record, [TabSession("PANE-H", "conv", 1, False, "idle", None, None)])
    resume = map_resume_command_to_host_resume(closed.resume_command, "conv")
    assert resume is not None
    assert shlex.split(resume.model_flags)[2:] == ["--disallowedTools=Agent", "--disallowedTools=Bash(uv run pytest:*)"]


def test_lead_role_and_skill_say_no_browser_unless_the_task_says_so() -> None:
    assert "No browser (Chrome, Playwright) unless the task says so, then a hidden tab group" in ROLE_TEMPLATE
    assert "{verify}" in ROLE_TEMPLATE
    assert " ".join(BROWSER_RULE.split()) in " ".join(SKILL.read_text().split())


def test_a_project_config_with_a_byte_order_mark_is_read(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text("﻿" + json.dumps({"mcpServers": {"repo-db": {}}}), encoding="utf-8")

    assert list_project_mcp_servers(tmp_path) == ["repo-db"]


def test_a_sixth_worker_under_one_lead_is_refused_and_the_five_are_named_oldest_first(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    team = Team(bridge_env, spawn_process)
    raw = json.loads(bridge_env.stub_tree.read_text())
    sessions = raw["result"]["tree"]["workspaces"][0]["sessions"]
    sessions += [
        {"id": f"TAB-W{n}", "name": f"Task {n}", "status": "completed" if n == 2 else "active", "parent": "TAB-A",
         "statusChangedAt": 1000}
        for n in range(1, 6)
    ]  # fmt: skip
    sessions.append({"id": "TAB-X", "name": "Elsewhere", "status": "active", "parent": "TAB-B"})
    bridge_env.stub_tree.write_text(json.dumps(raw))
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")

    done = subprocess.run(
        _worker_argv("Task 6", bridge_env.root),
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip

    assert done.returncode != 0
    assert "5 of at most 5 workers already run under this lead" in done.stderr
    assert "- Task 2: age unknown, done, idle for " in done.stderr
    assert "Elsewhere" not in done.stderr
    log = bridge_env.stub_log.read_text() if bridge_env.stub_log.exists() else ""
    assert not [line for line in log.splitlines() if line.startswith("session new")]

    sessions[:] = [s for s in sessions if s["id"] != "TAB-W1"]
    sessions.append({"id": "TAB-W", "name": "Task 6", "status": "active"})
    bridge_env.stub_tree.write_text(json.dumps(raw))
    done = subprocess.run(
        _worker_argv("Task 6", bridge_env.root),
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    assert "workers already run" not in done.stderr
    assert [line for line in bridge_env.stub_log.read_text().splitlines() if line.startswith("session new")]


def _run_as_assistant(
    bridge_env: BridgeEnv, pid: int, *extra: str, name: str = "Fix export"
) -> subprocess.CompletedProcess[str]:
    env = dict(bridge_env.env, CLAUDE_PID=str(pid), AGTERM_SESSION_ID="TAB-A")
    argv = [*_worker_argv(name, bridge_env.root), *extra]
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)


def _session_starts(bridge_env: BridgeEnv) -> list[str]:
    log = bridge_env.stub_log.read_text() if bridge_env.stub_log.exists() else ""
    return [line for line in log.splitlines() if line.startswith("session new")]


@pytest.mark.parametrize("extra", [(), ("--urgent-no-lead", "  "), ("--urgent-no-lead", "")])
def test_the_assistant_starts_no_worker_without_a_reason_for_going_past_the_leads(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, extra: tuple[str, ...]
) -> None:
    team = Team(bridge_env, spawn_process)
    assert bridge_env.cli("handle", "aide", pid=team.a).returncode == 0

    done = _run_as_assistant(bridge_env, team.a, *extra)

    assert done.returncode == 2
    assert "bridge send <lead>" in done.stderr or "needs the reason" in done.stderr, done.stderr
    assert '--urgent-no-lead "<reason>"' in done.stderr
    assert _session_starts(bridge_env) == []


def test_the_assistant_starts_an_urgent_worker_and_guild_urgent_lists_why(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    team = Team(bridge_env, spawn_process)
    assert bridge_env.cli("handle", "aide", pid=team.a).returncode == 0
    raw = json.loads(bridge_env.stub_tree.read_text())
    raw["result"]["tree"]["workspaces"][0]["sessions"].append(
        {"id": "TAB-W", "name": "O Fix export", "status": "active"}
    )
    bridge_env.stub_tree.write_text(json.dumps(raw))

    done = _run_as_assistant(bridge_env, team.a, "--urgent-no-lead", "prod is down and no lead answers")

    assert done.returncode == 0, done.stderr
    assert len(_session_starts(bridge_env)) == 1
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a))
    audit = subprocess.run(
        [str(VENV_BIN / "guild"), "urgent"], env=env, capture_output=True, text=True, timeout=30, check=True
    ).stdout
    assert "no lead: prod is down and no lead answers" in audit and "'Fix export'" in audit
    assert "prod alarm" not in audit


def test_only_the_assistant_may_give_the_no_lead_reason(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0

    done = _run_as_assistant(bridge_env, team.a, "--urgent-no-lead", "urgent")

    assert done.returncode == 2 and "--urgent-no-lead is aide's only" in done.stderr, done.stderr
    assert _session_starts(bridge_env) == []


def test_the_refusal_says_each_workers_age_and_last_state_and_the_cap_comes_from_config() -> None:
    from bridge.workers import LiveWorker, map_workers_to_cap_refusal

    hour = 3_600_000
    workers = [
        LiveWorker("b", "Newer", "active", 10 * hour, 9 * hour),
        LiveWorker("a", "Older", "completed", 9 * hour, 2 * hour),
    ]
    lines = map_workers_to_cap_refusal(workers, 2, 11 * hour).splitlines()
    assert lines[1:] == ["- Older: started 9h ago, done, idle for 2h", "- Newer: started 2h ago, working for 1h"]


def _queue_a_worker(bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0, "a lead queues it, as bridge would type a lead's mail"
    for key, value in bridge_env.env.items():
        monkeypatch.setenv(key, value)
    config_path = Path(bridge_env.env["BRIDGE_CONFIG"])
    config_path.write_text(config_path.read_text() + "laptop_agent_cap = 1\n")
    with bridge_env.connect() as conn:
        conn.execute("UPDATE instances SET status = 'active' WHERE ended_at IS NULL")
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")

    queued = subprocess.run(
        _worker_argv("Task", bridge_env.root),
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip

    assert queued.returncode == 0, queued.stderr
    assert "queued 'Task' (place 1)" in queued.stdout and "laptop cap is 1" in queued.stdout
    log = bridge_env.stub_log
    assert not log.exists() or "session new" not in log.read_text()
    assert len(list((bridge_env.state_dir / "worker-queue").glob("*.json"))) == 1


def test_laptop_cap_queues_a_worker_and_serve_starts_it_when_a_slot_frees(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue_a_worker(bridge_env, spawn_process, monkeypatch)
    log = bridge_env.stub_log
    state = DashboardState(load_config())
    state.start_queued_workers_once()
    assert not log.exists() or "session new" not in log.read_text(), "still at the cap"

    with bridge_env.connect() as conn:
        conn.execute("UPDATE instances SET status = 'idle' WHERE ended_at IS NULL")
    state.start_queued_workers_once()

    launches = [line for line in bridge_env.stub_log.read_text().splitlines() if line.startswith("session new")]
    assert len(launches) == 1 and "--parent TAB-A" in launches[0]
    assert list((bridge_env.state_dir / "worker-queue").glob("*.json")) == []
    with bridge_env.connect() as conn:
        text = conn.execute("SELECT body FROM messages ORDER BY id DESC LIMIT 1").fetchone()[0]
        assert_given_at_next_turn(conn, "conv-a", "Your queued worker 'O Task' has started")
    assert "Your queued worker 'O Task' has started" in text


def test_a_queued_worker_whose_tab_fails_stays_queued_and_its_lead_is_told_once(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue_a_worker(bridge_env, spawn_process, monkeypatch)
    with bridge_env.connect() as conn:
        conn.execute("UPDATE instances SET status = 'idle' WHERE ended_at IS NULL")
    state = DashboardState(load_config())
    queue = bridge_env.state_dir / "worker-queue"

    with mock.patch("bridge.workers.run_agterm", return_value=None):
        state.start_queued_workers_once()
        state.start_queued_workers_once()

    assert len(list(queue.glob("*.json"))) == 1 and list(queue.glob("*.starting")) == []
    with bridge_env.connect() as conn:
        bodies = [r[0] for r in conn.execute("SELECT body FROM messages WHERE body LIKE 'Your queued worker%'")]
    assert bodies == ["Your queued worker 'O Task' could not start (agterm could not create the tab): it stays queued."]
    state.start_queued_workers_once()
    assert list(queue.iterdir()) == []


def test_a_queued_worker_tab_is_created_with_the_database_free_for_other_writers(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue_a_worker(bridge_env, spawn_process, monkeypatch)
    with bridge_env.connect() as conn:
        conn.execute("UPDATE instances SET status = 'idle' WHERE ended_at IS NULL")

    def create_tab(_config: object, _args: list[str]) -> str:
        with bridge_env.connect() as other:
            other.execute("PRAGMA busy_timeout = 0")
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        return json.dumps({"result": {"id": "TAB-W"}})

    with mock.patch("bridge.workers.run_agterm", side_effect=create_tab):
        DashboardState(load_config()).start_queued_workers_once()

    with bridge_env.connect() as conn:
        assert conn.execute("SELECT parent_session FROM tab_parents WHERE agterm_session = 'TAB-W'").fetchone()[0] == (
            "TAB-A"
        )


def test_a_local_worker_starts_on_the_pinned_model(tmp_path: Path) -> None:
    argv = shlex.split(build_worker_claude_command(tmp_path, "Your brief is in x", "claude-opus-5-5"))
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert "--model" not in shlex.split(build_worker_claude_command(tmp_path, "Your brief is in x"))


def test_a_model_switch_dialog_is_confirmed_once_and_the_switch_is_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge import cli_guild
    from bridge.config import Config

    screens = ["Switch model?\n\u276f 1. Yes, switch to Fable 5.2\n  2. No, go back", "⎿  Set model to Fable 5.2"]
    typed: list[list[str]] = []

    def run_agterm(config: Config, args: list[str]) -> str:
        typed.append(args)
        return ""

    monkeypatch.setattr(
        cli_guild, "read_screen_tail", mock.create_autospec(cli_guild.read_screen_tail, side_effect=screens)
    )
    monkeypatch.setattr(cli_guild, "run_agterm", run_agterm)
    monkeypatch.setattr(cli_guild.time, "sleep", mock.create_autospec(time.sleep))
    assert cli_guild.confirm_model_switch(Config(), "S1") == "switched"
    assert typed == [["session", "type", "--target", "S1", "\r"]]


def test_a_tab_is_known_on_a_model_by_its_footer() -> None:
    from bridge.cli_guild import convert_model_to_label, is_on_model

    assert convert_model_to_label("claude-opus-5-5") == "opus 5.5"
    assert convert_model_to_label("claude-fable-5-2") == "fable 5.2"
    assert convert_model_to_label("opus") == "opus"
    screen = "\u2500" * 40 + "\n\u276f \n" + "\u2500" * 40 + "\n  Opus 5.5 | 41% ctx | ~/acme-co\n  -- INSERT --"
    assert is_on_model(screen, "claude-opus-5-5") and not is_on_model(screen, "claude-fable-5-2")
    assert is_on_model(screen, "opus")


def test_a_busy_tab_reads_queued_not_stuck(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Typed while a turn runs, /model waits as the next prompt: five tabs reported 'stuck' and all switched later."""
    from bridge import cli_guild
    from bridge.config import Config

    monkeypatch.setattr(
        cli_guild, "read_screen_tail", mock.create_autospec(cli_guild.read_screen_tail, return_value="busy")
    )
    monkeypatch.setattr(
        cli_guild, "type_when_idle", mock.create_autospec(cli_guild.type_when_idle, return_value="stuck")
    )
    monkeypatch.setattr(
        cli_guild, "confirm_model_switch", mock.create_autospec(cli_guild.confirm_model_switch, return_value=None)
    )
    monkeypatch.setattr(
        cli_guild, "is_surface_locked", mock.create_autospec(cli_guild.is_surface_locked, return_value=False)
    )
    conn: Any = mock.Mock()
    conn.execute.return_value.fetchone.return_value = {"surface": "P1", "agterm_session": "S1"}
    args: Any = mock.Mock(model="claude-opus-5-5", names=["alex"], all=False)
    printed: list[str] = []

    def capture_print(*a: object, **k: object) -> None:
        printed.append(" ".join(map(str, a)))

    monkeypatch.setattr("builtins.print", capture_print)
    assert cli_guild.cmd_lead_model(args, conn, Config()) == 0
    assert printed[0].startswith("alex: queued")


def test_an_open_model_switch_dialog_ends_the_wait_for_the_input_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dialog hides the input box: the command waited two minutes for the box and only then confirmed."""
    from bridge import cli_guild
    from bridge.config import Config

    screens = ["\u276f ", "Switch model?\n\u276f 1. Yes, switch to Opus 5.6\n  2. No, go back"]
    wanted: list[bool] = []

    def type_when_idle(config: Config, session: str, pane: str, command: str, still_wanted: Any, **_: object) -> str:
        wanted.extend([still_wanted(), still_wanted()])
        return "unwanted"

    monkeypatch.setattr(
        cli_guild, "read_screen_tail", mock.create_autospec(cli_guild.read_screen_tail, side_effect=["", *screens])
    )
    monkeypatch.setattr(cli_guild, "type_when_idle", type_when_idle)
    confirm = mock.create_autospec(cli_guild.confirm_model_switch, return_value="switched")
    monkeypatch.setattr(cli_guild, "confirm_model_switch", confirm)
    monkeypatch.setattr(
        cli_guild, "is_surface_locked", mock.create_autospec(cli_guild.is_surface_locked, return_value=False)
    )
    conn: Any = mock.Mock()
    conn.execute.return_value.fetchone.return_value = {"surface": "P1", "agterm_session": "S1"}
    args: Any = mock.Mock(model="claude-opus-5-6", names=["alex"], all=False)

    assert cli_guild.cmd_lead_model(args, conn, Config()) == 0
    assert wanted == [True, False] and confirm.call_count == 1


def test_the_codex_rule_reaches_only_a_worker_on_a_host_where_codex_runs(tmp_path: Path) -> None:
    from bridge.config import Config
    from bridge.db import connect

    conn = connect(tmp_path / "bridge.db")
    config = Config(owner_name="Sam", assistant_handle="aide")
    here = cli_guild.build_worker_brief(conn, config, "Task", "bridge send alex")
    away = cli_guild.build_worker_brief(conn, config, "Task", "gbridge send alex", "note", codex_runs_here=False)
    assert "timeout 1800 codex exec ... </dev/null" in here
    assert "codex exec" not in away and "Stage files by path" in away
