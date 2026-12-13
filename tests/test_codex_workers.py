import json
import os
import shlex
import stat
import subprocess
import time
from pathlib import Path

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess
from test_leads import Team

from bridge import cli_guild
from bridge.codex import convert_usage_to_day_line, read_codex_usage, write_worker_launcher
from bridge.config import load_config
from bridge.workers import ChildTab, TabSession, map_tab_to_closed_records

HANDLE = "old-a"


def _use_codex_home(bridge_env: BridgeEnv, home: Path, agent: str = "codex", logged_in: bool = True) -> None:
    home.mkdir(parents=True, exist_ok=True)
    if logged_in:
        (home / "auth.json").write_text("{}")
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(f'worker_host = "devbox"\nworker_codex_homes = {{ {HANDLE} = "{home}" }}\n' + config.read_text())
    with bridge_env.connect() as conn:
        conn.execute("UPDATE instances SET agent = ? WHERE conversation_id = 'conv-a'", (agent,))


def _run_worker(
    bridge_env: BridgeEnv, team: Team, monkeypatch: pytest.MonkeyPatch, model: str | None = "opus", *extra: str
) -> int:
    for key, value in {**bridge_env.env, "CLAUDE_PID": str(team.a), "AGTERM_SESSION_ID": "TAB-A"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli_guild, "_await_host_worker_start", lambda *_args, **_kwargs: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    argv = ["worker", "Check claims", "--cwd", str(bridge_env.root), "--prompt", "Verify the claim"]
    argv += [*(["--model", model] if model else []), *extra]
    return cli_guild.main(argv)


def _launch_line(bridge_env: BridgeEnv) -> str:
    [launch] = [line for line in bridge_env.stub_log.read_text().splitlines() if line.startswith("session new")]
    return launch


@pytest.mark.parametrize(("alias", "effort"), [("opus", "high"), ("sonnet", "medium"), ("haiku", "low")])
def test_a_codex_leads_worker_starts_codex_here_in_its_home_on_the_mapped_effort(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    alias: str,
    effort: str,
) -> None:
    team = Team(bridge_env, spawn_process)
    home = bridge_env.root / "codex-workers"
    _use_codex_home(bridge_env, home)

    assert _run_worker(bridge_env, team, monkeypatch, alias) == 0

    out = capsys.readouterr().out
    assert "on this Mac: Codex workers run only here" in out
    assert f"Check claims (codex, effort {effort})" in out
    [brief] = (Path(bridge_env.env["BRIDGE_STATE_DIR"]) / "worker-briefs").glob("*.md")
    assert f"Your engine and model: codex, effort {effort}." in brief.read_text()
    launch = _launch_line(bridge_env)
    assert "--name Check claims" in launch
    assert "claude " not in launch and "--settings" not in launch
    launcher = Path(launch.split("worker-launchers/", 1)[0].rsplit(" ", 1)[-1].lstrip("'") + "worker-launchers")
    [script] = launcher.glob("codex-*.sh")
    text = script.read_text()
    assert f"CODEX_HOME={home}" in text
    assert f"-c model_reasoning_effort={effort}" in text and " -m " not in text
    assert "--dangerously-bypass-approvals-and-sandbox" in text and "--no-daemon" in text
    assert "Your brief is in" in launch


def test_a_codex_leads_worker_without_model_passes_no_model_and_no_effort_and_its_tab_has_no_letter(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)
    _use_codex_home(bridge_env, bridge_env.root / "codex-workers")

    assert _run_worker(bridge_env, team, monkeypatch, None) == 0

    assert "Check claims (codex, the home's effort)" in capsys.readouterr().out
    [brief] = (Path(bridge_env.env["BRIDGE_STATE_DIR"]) / "worker-briefs").glob("*.md")
    assert "Your engine and model: codex, the home's effort." in brief.read_text()
    launch = _launch_line(bridge_env)
    assert "--name Check claims" in launch
    launcher = Path(launch.split("worker-launchers/", 1)[0].rsplit(" ", 1)[-1].lstrip("'") + "worker-launchers")
    [script] = launcher.glob("codex-*.sh")
    text = script.read_text()
    assert " -m " not in text and "model_reasoning_effort" not in text


def test_a_claude_worker_without_model_is_refused_and_starts_nothing(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)

    assert _run_worker(bridge_env, team, monkeypatch, None) == 2

    assert "--model is required for a Claude worker" in capsys.readouterr().err

    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text()


def test_a_codex_leads_worker_is_refused_until_its_home_has_a_login_and_told_the_command(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    team = Team(bridge_env, spawn_process)
    home = bridge_env.root / "codex-workers"
    _use_codex_home(bridge_env, home, logged_in=False)

    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")
    argv = [str(VENV_BIN / "guild"), "worker", "Check claims", "--prompt", "Verify the claim", "--model", "opus"]

    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)

    assert done.returncode != 0
    assert f"CODEX_HOME={home} codex login" in done.stderr
    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text()


def test_a_codex_leads_worker_is_refused_in_a_folder_the_owner_never_trusted(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)
    _use_codex_home(bridge_env, bridge_env.root / "codex-workers")
    (Path(bridge_env.env["CLAUDE_CONFIG_DIR"]) / ".claude.json").write_text('{"projects": {}}')

    assert _run_worker(bridge_env, team, monkeypatch) == 2

    assert "worker_trust_roots" in capsys.readouterr().err
    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text()


def test_a_lead_back_on_claude_starts_claude_workers_though_a_codex_home_is_set(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = Team(bridge_env, spawn_process)
    _use_codex_home(bridge_env, bridge_env.root / "codex-workers", agent="claude")
    monkeypatch.setattr(cli_guild, "_start_host_worker", lambda *_args: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]

    assert _run_worker(bridge_env, team, monkeypatch) == 0

    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text(), "went to host"


def test_engine_claude_gives_a_codex_lead_a_claude_worker_at_the_given_model_and_the_output_names_it(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)
    _use_codex_home(bridge_env, bridge_env.root / "codex-workers")
    monkeypatch.setattr(cli_guild, "_await_worker_start", lambda *_args, **_kwargs: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]

    assert _run_worker(bridge_env, team, monkeypatch, "sonnet", "--engine", "claude", "--local") == 0

    assert "(claude, sonnet)" in capsys.readouterr().out
    launch = _launch_line(bridge_env)
    assert "claude " in launch and "--model claude-sonnet-5-5" in launch and "worker-launchers" not in launch
    [brief] = (Path(bridge_env.env["BRIDGE_STATE_DIR"]) / "worker-briefs").glob("*.md")
    assert "Your engine and model: claude, sonnet." in brief.read_text()


def test_engine_codex_is_named_in_the_output_and_the_brief_for_a_codex_lead(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)
    _use_codex_home(bridge_env, bridge_env.root / "codex-workers")

    assert _run_worker(bridge_env, team, monkeypatch, "opus", "--engine", "codex") == 0

    assert "(codex, effort high)" in capsys.readouterr().out
    [brief] = (Path(bridge_env.env["BRIDGE_STATE_DIR"]) / "worker-briefs").glob("*.md")
    assert "Your engine and model: codex, effort high." in brief.read_text()


def test_engine_codex_is_refused_where_no_codex_home_applies(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)

    assert _run_worker(bridge_env, team, monkeypatch, "opus", "--engine", "codex") == 2

    assert "--engine codex needs a Codex home" in capsys.readouterr().err
    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text()


def _write_fake_codex(bin_dir: Path, out: Path) -> None:
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(
        "#!/bin/bash\n"
        f'{{ echo "pid=$$"; env | grep -E "^(CLAUDE_PID|CODEX_HOME|BRIDGE_LAUNCHER|CLAUDECODE|CODEX_THREAD_ID)="; '
        f'printf "arg=%s\\n" "$@"; }} > {shlex.quote(str(out))}\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)


@pytest.mark.parametrize("resume", [False, True])
def test_the_launcher_is_the_pid_bridge_knows_and_resumes_its_thread_with_a_prompt(
    tmp_path: Path, resume: bool
) -> None:
    out = tmp_path / "out.txt"
    _write_fake_codex(tmp_path / "bin", out)
    launcher = write_worker_launcher(tmp_path / "launchers", tmp_path / "home", "medium")
    (tmp_path / "repo v1.2").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "repo v1.2")
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "CLAUDECODE": "1", "CODEX_THREAD_ID": "x"}
    env["PWD"] = str(tmp_path / "link")
    args = ["resume", "thread-1"] if resume else ["Your brief is in b.md. Read it and do it."]

    subprocess.run([str(launcher), *args], env=env, cwd=tmp_path / "link", timeout=10, check=True)

    lines = out.read_text().splitlines()
    pid = lines[0].removeprefix("pid=")
    assert f"CLAUDE_PID={pid}" in lines, "exec keeps the pid, so CLAUDE_PID is the running Codex"
    assert f"CODEX_HOME={tmp_path / 'home'}" in lines
    assert f"BRIDGE_LAUNCHER={launcher}" in lines
    assert not any(line.startswith(("CLAUDECODE=", "CODEX_THREAD_ID=")) for line in lines)
    passed = [line.removeprefix("arg=") for line in lines if line.startswith("arg=")]
    assert "-m" not in passed
    at = passed.index("model_reasoning_effort=medium")
    real = os.path.realpath(tmp_path / "repo v1.2")
    assert passed[at + 1 : at + 3] == [
        "-c",
        f'projects={{"{real}"={{trust_level="trusted"}}}}',
    ]
    if resume:
        assert passed[-3:-1] == ["resume", "thread-1"] and passed[-1].startswith("[bridge] This tab was reopened")
    else:
        assert passed[-1] == args[0]


def test_one_launcher_file_per_home_and_effort(tmp_path: Path) -> None:
    first = write_worker_launcher(tmp_path, tmp_path / "home", "high")

    assert write_worker_launcher(tmp_path, tmp_path / "home", "high") == first
    assert write_worker_launcher(tmp_path, tmp_path / "home", "low") != first
    assert write_worker_launcher(tmp_path, tmp_path / "home", None) != first


def _codex_session(tmp_path: Path) -> TabSession:
    rollout = tmp_path / "home" / "sessions" / "2026" / "11" / "29" / "rollout-2026-11-29T10-00-00-thread-1.jsonl"
    return TabSession("PANE-W", "thread-1", 999_999, False, "idle", str(rollout), "/work/tree")


def test_a_closed_codex_worker_reopens_by_its_launchers_pin_in_its_folder(tmp_path: Path) -> None:
    pin = "/state/worker-launchers/codex-abc.sh resume thread-1"
    tab = ChildTab("TAB-W", "O Check", "Work", None, ("PANE-W",), (), pin, "/elsewhere", "TAB-A")

    [record] = map_tab_to_closed_records(tab, [_codex_session(tmp_path)])

    assert record.resume_command == f"cd /work/tree && {pin}"


def test_an_unpinned_codex_worker_resumes_in_its_codex_home_not_as_claude(tmp_path: Path) -> None:
    tab = ChildTab("TAB-W", "O Check", "Work", None, ("PANE-W",), (), None, None, "TAB-A")

    [record] = map_tab_to_closed_records(tab, [_codex_session(tmp_path)])

    assert record.resume_command == f"cd /work/tree && CODEX_HOME={tmp_path / 'home'} codex resume thread-1"


def _write_rollout(home: Path, day: str, name: str, events: list[dict[str, object]]) -> Path:
    path = home / "sessions" / day / f"rollout-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


def _token_count(at: str, used: float, reached: str | None = None) -> dict[str, object]:
    limits = {"primary": {"used_percent": used, "window_minutes": 10080, "resets_at": 1796200549},
              "secondary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": None},
              "rate_limit_reached_type": reached}  # fmt: skip
    return {"timestamp": at, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}


def test_codex_usage_is_the_newest_limits_any_home_saw(tmp_path: Path) -> None:
    reviews, workers = tmp_path / "reviews", tmp_path / "workers"
    _write_rollout(reviews, "2026/11/28", "a", [_token_count("2026-11-28T09:00:00Z", 30.0)])
    newest = _write_rollout(workers, "2026/11/29", "b", [_token_count("2026-11-29T09:00:00Z", 44.0), {"type": "x"}])
    os.utime(newest, (time.time(), time.time()))

    usage = read_codex_usage([reviews, workers, tmp_path / "missing"])

    assert usage is not None
    assert usage.windows == ((300, 12.0, None), (10080, 44.0, 1796200549000))
    now = usage.at_ms + 90 * 60_000
    line = convert_usage_to_day_line(usage, now)
    assert line.startswith("Codex account: 12% of 5h used; 44% of the week used, resets ")
    assert line.endswith("(seen 1h30m ago)")


def test_a_reached_limit_leads_the_line_and_no_rollout_says_so(tmp_path: Path) -> None:
    _write_rollout(tmp_path, "2026/11/29", "a", [_token_count("2026-11-29T09:00:00Z", 100.0, "primary")])

    usage = read_codex_usage([tmp_path])

    assert usage is not None
    assert convert_usage_to_day_line(usage, usage.at_ms).startswith("Codex account: LIMIT REACHED (primary); ")
    assert convert_usage_to_day_line(read_codex_usage([tmp_path / "none"]), 0).startswith("Codex account: no usage")


@pytest.mark.parametrize(("agent", "started"), [("codex", 0), ("claude", 1)])
def test_a_codex_workers_start_is_read_from_its_instance_which_has_no_kind(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    started: int,
) -> None:
    Team(bridge_env, spawn_process)
    monkeypatch.setattr(cli_guild, "HOST_WORKER_START_WAIT_S", 1)
    monkeypatch.setattr(cli_guild, "read_screen_tail", lambda *_args: "")  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with bridge_env.connect() as conn:
        conn.execute(
            "UPDATE instances SET agent = ?, kind = NULL, status = 'active' WHERE conversation_id = 'conv-a'", (agent,)
        )
        conn.commit()
        assert cli_guild._await_host_worker_start(conn, load_config(), "TAB-A", codex=True) == started  # pyright: ignore[reportPrivateUsage]

    assert ("started" if started == 0 else "NOT started") in capsys.readouterr().out


def test_deny_is_refused_for_a_codex_worker(
    bridge_env: BridgeEnv,
    spawn_process: SpawnProcess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    team = Team(bridge_env, spawn_process)
    _use_codex_home(bridge_env, bridge_env.root / "codex-workers")

    assert _run_worker(bridge_env, team, monkeypatch, "opus", "--deny", "Agent") == 2

    assert "--deny sets Claude Code deny rules, and this worker would run Codex" in capsys.readouterr().err
    assert not bridge_env.stub_log.exists() or "session new" not in bridge_env.stub_log.read_text()
