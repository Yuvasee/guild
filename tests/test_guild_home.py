"""Where a Guild keeps its things: at today's paths with nothing set, or whole inside GUILD_HOME and its own Claude
folder."""

import json
import os
import pwd
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from conftest import VENV_BIN, SpawnProcess

from bridge.config import Config, is_scratch_state_on_live_sessions
from bridge.leads import sync_team_tab

HOOKS_WITH_NOTHING_SET = Path(__file__).with_name("hooks_with_nothing_set.json")
"""What install-hooks and install-codex-hooks write. Changed a hook on purpose? Write what this test read here."""

READ_INSTALLED_HOOKS = """
import json, sys
from pathlib import Path
from bridge.install import install_codex_hooks, install_hooks
from bridge.rewake_marks import install_waiter_script
out = Path(sys.argv[1])
waiter = install_waiter_script()
install_hooks(out / "settings.json", "/opt/bin/bridge-hook", waiter_script=waiter, secret_dirs=("~/.keys",))
install_codex_hooks(out, "/opt/bin/bridge-hook", ("~/.keys",))
print(json.dumps({n: json.loads((out / f"{n}.json").read_text())["hooks"] for n in ("settings", "hooks")}))
"""


def run_in_guild(code: str, home: Path, *argv: str, **guild_env: str) -> Any:
    """In a process of its own: some paths are settled at import."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("BRIDGE_", "CLAUDE", "GUILD_", "AGTERM_"))}
    env = {**kept, "HOME": str(home), **guild_env}
    done = subprocess.run([sys.executable, "-c", code, *argv], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def read_installed_hooks(home: Path, out: Path, **guild_env: str) -> str:
    out.mkdir()
    hooks = run_in_guild(READ_INSTALLED_HOOKS, home, str(out), **guild_env)
    return json.dumps(hooks, indent=1, ensure_ascii=False).replace(str(home), "<HOME>") + "\n"


READ_PLACES = """
import json
from pathlib import Path
from bridge import cli, config, host_side, leads, pages, remote, service
settings = config.load_config()
probes = []
remote._run_usage_probe = lambda *args: probes.append(args[4])
remote.collect_local_usage(False, ())
plist = service.map_port_to_plist("bridge", settings.dashboard_port, config.state_dir() / "serve.log", "/usr/bin")
print(json.dumps({
    "state": str(config.state_dir()),
    "database": str(config.db_path()),
    "config": str(config.config_path()),
    "sessions": str(config.claude_sessions_dir()),
    "projects": str(config.claude_projects_dir()),
    "settings": str(cli.DEFAULT_SETTINGS),
    "claude_json": host_side.claude_json_path(),
    "usage_log": probes[0]["~/.guild/usage-by-tab.tsv"],
    "usage_projects": probes[0]["~/.claude/projects"],
    "review_doc_spec": str(Path(leads.REVIEW_DOC_SPEC).expanduser()),
    "slack_token": str(config.slack_token_path()),
    "label": service.LABEL,
    "plist": str(service.plist_path()),
    "plist_env": plist["EnvironmentVariables"],
    "port": settings.dashboard_port,
    "workspace": settings.guild_workspace,
    "page": pages.pages_base_url(),
    "cited": pages.find_local_citations("http://127.0.0.1:8765/p/first http://localhost:8790/p/second /p/bare"),
    "scratch": config.is_scratch_state_on_live_sessions(),
}))
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


def test_with_nothing_set_every_place_and_hook_is_where_it_always_was(home: Path, tmp_path: Path) -> None:
    places = run_in_guild(READ_PLACES, home)

    assert places == {
        "state": f"{home}/.local/state/bridge",
        "database": f"{home}/.local/state/bridge/bridge.db",
        "config": f"{home}/.config/bridge/config.toml",
        "sessions": f"{home}/.claude/sessions",
        "projects": f"{home}/.claude/projects",
        "settings": f"{home}/.claude/settings.json",
        "claude_json": f"{home}/.claude.json",
        "usage_log": f"{home}/.guild/usage-by-tab.tsv",
        "usage_projects": f"{home}/.claude/projects",
        "review_doc_spec": f"{home}/.claude/skills/bridge/review-doc.md",
        "slack_token": f"{home}/.secrets/slack",
        "label": "dev.bridge.serve",
        "plist": f"{home}/Library/LaunchAgents/dev.bridge.serve.plist",
        "plist_env": {"PATH": "/usr/bin", "HOME": str(home)},
        "port": 8765,
        "workspace": "\U0001f441 GUILD",
        "page": "http://127.0.0.1:8765/p/",
        "cited": ["first", "bare"],
        "scratch": False,
    }
    assert read_installed_hooks(home, tmp_path / "out") == HOOKS_WITH_NOTHING_SET.read_text()


def test_a_guild_with_its_own_home_keeps_everything_in_it_and_its_claude_folder(home: Path, tmp_path: Path) -> None:
    guild, claude = home / ".guild-my shop", home / "claude-shop"
    guild.mkdir()
    (guild / "config.toml").write_text('dashboard_port = 8790\nguild_workspace = "SHOP"\n')
    own = {"GUILD_HOME": str(guild), "CLAUDE_CONFIG_DIR": str(claude)}

    places = run_in_guild(READ_PLACES, home, **own)
    hooks = read_installed_hooks(home, tmp_path / "out", **own)

    assert [places.pop(key) for key in ("label", "port", "workspace", "page", "cited", "scratch")] == [
        "dev.bridge.serve.my shop", 8790, "SHOP", "http://127.0.0.1:8790/p/", ["second", "bare"], False,
    ]  # fmt: skip
    assert places.pop("plist") == f"{home}/Library/LaunchAgents/dev.bridge.serve.my shop.plist"
    assert places.pop("plist_env") == {"PATH": "/usr/bin", "HOME": str(home), **own}
    outside = [p for p in places.values() if not any(Path(p).is_relative_to(folder) for folder in (guild, claude))]
    assert outside == []
    codex_commands = [
        e["command"] for groups in json.loads(hooks)["hooks"].values() for g in groups for e in g["hooks"]
    ]
    assert all(f"env GUILD_HOME='<HOME>/{guild.name}' /opt/bin/bridge-hook" in c for c in codex_commands)
    waiter = (guild / "state/bin/bridge-rewake.sh").read_text()
    assert ".local/state" not in hooks + waiter
    assert f"state=${{BRIDGE_STATE_DIR:-{guild}/state}}\n" in waiter
    prompt_commands = [e["command"] for g in json.loads(hooks)["settings"]["UserPromptSubmit"] for e in g["hooks"]]
    (guild / "state/rewake").mkdir()
    mark_busy = prompt_commands[-1].replace("<HOME>", str(home))
    subprocess.run(["sh", "-c", mark_busy], env={"HOME": str(home), "CLAUDE_PID": "7"}, check=True)
    assert (guild / "state/rewake/7.busy").exists()


def test_an_installed_hook_writes_to_its_own_guild_when_the_session_has_no_guild_home(
    home: Path, tmp_path: Path, spawn_process: SpawnProcess
) -> None:
    guild = home / ".guild-my shop"
    hook = str(VENV_BIN / "bridge-hook")
    settings = tmp_path / "settings.json"
    install = f"""
import json
from pathlib import Path
from bridge.install import install_hooks, uninstall_hooks
settings = Path({str(settings)!r})
install_hooks(settings, {hook!r}, waiter_script=Path("/opt/bridge-rewake.sh"), secret_dirs=("~/.keys",))
first = json.loads(settings.read_text())["hooks"]
install_hooks(settings, {hook!r}, waiter_script=Path("/opt/bridge-rewake.sh"), secret_dirs=("~/.keys",))
again = json.loads(settings.read_text())["hooks"]
uninstall_hooks(settings)
print(json.dumps([first, again, json.loads(settings.read_text())["hooks"]]))
"""
    first, again, left = run_in_guild(install, home, GUILD_HOME=str(guild))
    commands = [e["command"] for groups in first.values() for g in groups for e in g["hooks"]]
    pid = spawn_process()
    payload = {"session_id": "S-1", "cwd": str(tmp_path), "hook_event_name": "SessionStart", "source": "startup"}
    env = {
        "HOME": str(home), "PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
        "CLAUDE_PID": str(pid), "AGTERM_PANE_ID": "PANE-1",
    }  # fmt: skip

    start = next(c for c in commands if c.endswith("bridge-hook SessionStart"))
    done = subprocess.run(
        ["sh", "-c", start], env=env, input=json.dumps(payload), capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr
    with sqlite3.connect(guild / "state/bridge.db") as conn:
        assert conn.execute("SELECT pid, conversation_id FROM instances").fetchall() == [(pid, "S-1")]
    assert not (home / ".local/state/bridge").exists()
    assert (again, left) == (first, {})
    carrier = f"env GUILD_HOME='{guild}' "
    assert [c for c in commands if c.count(carrier) < max(c.count(hook), "bridge-rewake.sh" in c)] == []


def test_with_only_the_guild_home_set_the_claude_folder_is_the_guilds_own(home: Path, tmp_path: Path) -> None:
    guild = home / ".guild-demo"

    places = run_in_guild(READ_PLACES, home, GUILD_HOME=str(guild))
    read_installed_hooks(home, tmp_path / "out", GUILD_HOME=str(guild))

    assert {key: places[key] for key in ("sessions", "projects", "settings", "claude_json", "usage_projects")} == {
        "sessions": f"{guild}/claude/sessions",
        "projects": f"{guild}/claude/projects",
        "settings": f"{guild}/claude/settings.json",
        "claude_json": f"{guild}/claude/.claude.json",
        "usage_projects": f"{guild}/claude/projects",
    }
    assert places["review_doc_spec"] == f"{guild}/claude/skills/bridge/review-doc.md"
    assert places["plist_env"]["CLAUDE_CONFIG_DIR"] == f"{guild}/claude"
    waiter = (guild / "state/bin/bridge-rewake.sh").read_text()
    assert f"${{CLAUDE_CONFIG_DIR:-{guild}/claude}}/sessions" in waiter


def test_hooks_installed_by_hand_with_only_the_guild_home_leave_the_first_guilds_settings_alone(home: Path) -> None:
    first = home / ".claude/settings.json"
    first.parent.mkdir()
    first.write_text('{"hooks":   {}}')
    guild = home / ".guild-demo"
    (guild / "claude").mkdir(parents=True)
    # Relative, as typed in the home folder: the hooks must still name the whole path.
    env = {"HOME": str(home), "PATH": f"{VENV_BIN}:/usr/bin:/bin", "GUILD_HOME": ".guild-demo"}

    done = subprocess.run(
        [VENV_BIN / "bridge", "install-hooks"], cwd=home, env=env, capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr
    assert first.read_text() == '{"hooks":   {}}'
    assert f"env GUILD_HOME={guild} " in (guild / "claude/settings.json").read_text()


def test_the_state_and_config_variables_still_win_over_the_guild_home(home: Path, tmp_path: Path) -> None:
    own = {"BRIDGE_STATE_DIR": str(tmp_path / "state"), "BRIDGE_CONFIG": str(tmp_path / "own.toml")}

    places = run_in_guild(READ_PLACES, home, GUILD_HOME=str(home / "shop"), **own)

    assert (places["state"], places["config"]) == tuple(own.values())


def test_a_guild_home_that_reads_the_accounts_own_claude_folder_is_still_a_scratch_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BRIDGE_STATE_DIR")
    monkeypatch.delenv("BRIDGE_CLAUDE_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("HOME", pwd.getpwuid(os.getuid()).pw_dir)
    monkeypatch.setenv("GUILD_HOME", str(tmp_path / "shop"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
    on_live_tabs = is_scratch_state_on_live_sessions()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

    assert (on_live_tabs, is_scratch_state_on_live_sessions()) == (True, False)


def test_a_second_guild_makes_its_own_workspace_and_leaves_an_old_named_one_alone() -> None:
    calls: list[list[str]] = []

    def answer(config: Config, argv: list[str]) -> str:
        calls.append(argv)
        if argv[0] == "tree":
            return '{"result": {"tree": {"workspaces": [{"id": "W-1", "name": "GUILD", "sessions": []}]}}}'
        return '{"result": {"id": "W-2"}}'

    with mock.patch("bridge.leads.run_agterm", answer):
        sync_team_tab(Config(guild_workspace="SHOP"), "S-1", "Ada", "blue", "scope")

    assert next(c for c in calls if c[0] == "workspace") == ["workspace", "new", "SHOP", "--json"]
    assert ["session", "move", "W-2", "--target", "S-1"] in calls
