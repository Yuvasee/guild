import json
import shlex
import socket
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest
from conftest import VENV_BIN
from test_guild_home import run_in_guild

from bridge.config import Config, map_toml_to_config
from bridge.db import connect
from bridge.hooks import handle_pre_tool_use
from bridge.new_guild import find_free_port

STATUS_HOOK = {"type": "command", "command": "'/opt/agterm/agent-status/agterm-claude-status.sh' blocked"}
OTHER_HOOK = {"type": "command", "command": "~/bin/notify.sh"}


@pytest.fixture
def mac(tmp_path: Path) -> Path:
    """A home folder with a first Guild whose settings, login and rules must not reach the second."""
    home = tmp_path / "mac"
    claude = home / ".claude"
    (claude / "skills/bridge").mkdir(parents=True)
    (claude / "skills/bridge/SKILL.md").write_text("run ~/.claude/skills/bridge/review_doc_check.py")
    (claude / "skills/bridge/house.md").write_text("first-guild-only-rule")
    outside = tmp_path / "elsewhere.md"
    outside.write_text("first-guild-only")
    (claude / "skills/bridge/linked.md").symlink_to(outside)
    (claude / "skills/bridge/review_doc_check.py").symlink_to(outside)
    (claude / "CLAUDE.md").write_text("first-guild-only-rule")
    (claude / ".credentials.json").write_text("first-guild-only-login")
    hooks = {
        "Stop": [{"hooks": [OTHER_HOOK, STATUS_HOOK]}, {"hooks": [OTHER_HOOK]}],
        "Notification": [{"matcher": "permission_prompt", "hooks": [STATUS_HOOK]}],
        "SessionStart": [{"hooks": [OTHER_HOOK]}],
    }
    (claude / "settings.json").write_text(json.dumps({"hooks": hooks, "env": {"KEY": "first-guild-only-value"}}))
    config = home / ".config/bridge/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        'owner_name = "Mira 👁"\nassistant_handle = "xavi"\nagtermctl = "/opt/agtermctl"\n'
        'issue_prefixes = ["first-guild-only"]\nsecret_dirs = ["~/.keys"]\n'
    )
    return home


def run_guild_new(home: Path, name: str, **guild_env: str) -> subprocess.CompletedProcess[str]:
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", **guild_env}
    return subprocess.run([VENV_BIN / "guild", "new", name], env=env, capture_output=True, text=True, check=False)


def list_files(home: Path) -> set[Path]:
    return {path for path in home.rglob("*") if path.is_symlink() or path.is_file()}


def test_guild_new_makes_a_whole_home_and_one_link(mac: Path) -> None:
    before = list_files(mac)

    done = run_guild_new(mac, "demo")

    assert done.returncode == 0, done.stderr
    home = mac / ".guild-demo"
    link = mac / ".local/bin/claude-demo"
    made = {p for p in list_files(mac) - before if not p.is_relative_to(mac / ".local/state/bridge")}
    assert {p for p in made if not p.is_relative_to(home)} == {link}
    assert link.resolve() == (home / "bin/claude-demo").resolve()
    assert {str(p.relative_to(home)) for p in made if p != link} == {
        "bin/claude-demo",
        "claude/settings.json",
        "claude/skills/bridge/SKILL.md",
        "claude/skills/bridge/review_doc_check.py",
        "config.toml",
        "people/people.toml",
    }
    assert "first-guild-only" not in "".join(p.read_text() for p in made)
    assert stat.S_IMODE(home.stat().st_mode) == stat.S_IMODE((home / "secrets").stat().st_mode) == 0o700
    assert f"GUILD_HOME={home} scripts/deploy.sh" in done.stdout
    assert "Start claude-demo --dangerously-skip-permissions" in done.stdout
    assert "'Bypass Permissions mode' warning yourself, bridge never does" in done.stdout
    assert 'add "~/.guild-demo" to secret_dirs in ~/.config/bridge/config.toml' in done.stdout
    skill = (home / "claude/skills/bridge/SKILL.md").read_text()
    assert skill == "run ~/.guild-demo/claude/skills/bridge/review_doc_check.py"


def test_the_new_config_loads_with_its_own_places_and_the_owners_names(mac: Path) -> None:
    assert run_guild_new(mac, "demo").returncode == 0
    home = mac / ".guild-demo"

    code = """
import json
from bridge.config import Config, load_config
loaded, unset = vars(load_config()), vars(Config())
print(json.dumps({k: v for k, v in loaded.items() if v != unset[k]}, default=str))
"""
    changed = run_in_guild(code, mac, GUILD_HOME=str(home))

    port = changed.pop("dashboard_port")
    assert port >= 8770
    assert changed == {
        "guild_workspace": "👁 DEMO",
        "owner_name": "Mira 👁",
        "assistant_handle": "xavi",
        "agtermctl": "/opt/agtermctl",
        "pages_dir": str(home / "pages"),
        "overlay_dir": str(home / "overlay"),
        "people_dir": str(home / "people"),
        "secret_dirs": [
            str(home / "secrets"), str(mac / ".guild"), str(mac / ".local/state/bridge"), str(mac / ".claude"),
            str(mac / ".config/bridge/config.toml"), "~/.keys",
        ],
    }  # fmt: skip


def test_only_the_hooks_that_report_a_tabs_status_are_copied(mac: Path) -> None:
    assert run_guild_new(mac, "demo").returncode == 0

    assert json.loads((mac / ".guild-demo/claude/settings.json").read_text()) == {
        "hooks": {
            "Stop": [{"hooks": [STATUS_HOOK]}],
            "Notification": [{"matcher": "permission_prompt", "hooks": [STATUS_HOOK]}],
        }
    }


def test_missing_hooks_and_skill_are_named_not_hidden(tmp_path: Path) -> None:
    done = run_guild_new(tmp_path, "demo")

    assert done.returncode == 0, done.stderr
    assert "note: no agterm status hooks to copy" in done.stdout
    assert "note: no bridge skill in" in done.stdout


@pytest.mark.parametrize("name", ["", "Demo", "1demo", "de mo", "../demo", "d" * 22, "demo\n"])
def test_a_bad_name_makes_nothing(mac: Path, name: str) -> None:
    done = run_guild_new(mac, name)

    assert done.returncode == 2
    assert "a Guild's name is" in done.stderr
    assert not list(mac.glob(".guild-*"))


def test_a_taken_home_or_link_and_a_run_from_a_second_guild_are_refused(mac: Path) -> None:
    assert run_guild_new(mac, "demo").returncode == 0
    config = mac / ".guild-demo/config.toml"
    config.write_text(config.read_text() + "# edited\n")

    again = run_guild_new(mac, "demo")
    assert again.returncode == 2 and "already exists" in again.stderr
    assert config.read_text().endswith("# edited\n")

    (mac / ".local/bin/claude-other").symlink_to("/nowhere")
    taken = run_guild_new(mac, "other")
    assert taken.returncode == 2 and "claude-other already exists" in taken.stderr

    inside = run_guild_new(mac, "third", GUILD_HOME=str(mac / ".guild-demo"))
    assert inside.returncode == 2 and "GUILD_HOME is set" in inside.stderr
    assert [p.name for p in mac.glob(".guild-*")] == [".guild-demo"]


def test_the_launcher_starts_claude_with_the_homes_folders_and_its_bin_first(mac: Path, tmp_path: Path) -> None:
    assert run_guild_new(mac, "demo").returncode == 0
    fake_bin = tmp_path / "fake"
    fake_bin.mkdir()
    fake = fake_bin / "claude"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$GUILD_HOME" "$CLAUDE_CONFIG_DIR" "$PATH" "$@"\n')
    fake.chmod(0o755)

    done = subprocess.run(
        [mac / ".local/bin/claude-demo", "--resume", "two words"],
        env={"HOME": str(mac), "PATH": f"{fake_bin}:/usr/bin:/bin"},
        capture_output=True, text=True, check=True,
    )  # fmt: skip

    home = mac / ".guild-demo"
    path = f"{home}/bin:{fake_bin}:/usr/bin:/bin"
    assert done.stdout.splitlines() == [str(home), f"{home}/claude", path, "--resume", "two words"]


def test_a_port_in_use_or_named_by_a_stopped_guild_is_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    first = find_free_port(8765)
    assert find_free_port(first) > first, "the first Guild's own port"
    stopped = tmp_path / ".guild-stopped/config.toml"
    stopped.parent.mkdir()
    stopped.write_text(f"dashboard_port = {first}\n")
    assert find_free_port(8765) > first
    stopped.unlink()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", first))
        assert find_free_port(8765) > first


BUILD_WORKER_COMMANDS = """
import json
from pathlib import Path
from bridge import workers
from bridge.cli_guild import build_worker_claude_command
from bridge.restore import build_restore_command
session = workers.TabSession("s", "conv", 1, False, "idle", None, "/work")
tab = workers.ChildTab("t", "fix", "w", None, (), (), None, None)
print(json.dumps([
    build_worker_claude_command(Path("/"), "Read it", "opus"),
    build_restore_command(["/opt/claude", "--model", "opus", "Read it"], "conv"),
    workers._build_resume_command(tab, session, "conv"),
]))
"""


@pytest.mark.parametrize("second", [False, True])
def test_a_worker_starts_and_resumes_through_its_guilds_launcher(tmp_path: Path, second: bool) -> None:
    home = tmp_path / ".guild-demo"
    launcher = f"{home}/bin/claude-demo"

    start, pinned, resume = run_in_guild(
        BUILD_WORKER_COMMANDS, tmp_path, **({"GUILD_HOME": str(home)} if second else {})
    )

    settings = shlex.split(start)[shlex.split(start).index("--settings") + 1]
    first = launcher if second else "claude"
    assert start == (f"{first} --dangerously-skip-permissions --no-chrome --model opus --settings {settings} 'Read it'")
    assert pinned == f"{launcher if second else '/opt/claude'} --model opus --resume conv"
    assert resume == f"cd /work && {first} --resume conv"


def test_the_live_release_named_in_a_claim_is_the_guilds_own(tmp_path: Path) -> None:
    home = tmp_path / ".guild-demo"
    home.mkdir()
    (home / "current").symlink_to(home / "releases/20261129T132037Z-f895d42fd63c/bridge")
    code = "import json; from bridge.claim_check import read_live_sha; print(json.dumps(read_live_sha()))"

    assert run_in_guild(code, tmp_path, GUILD_HOME=str(home)) == "f895d42fd63c"
    assert run_in_guild(code, tmp_path) is None
    code = """
import json
from bridge.claim_check import live_release_link
from bridge.config import map_path_to_shown
print(json.dumps(map_path_to_shown(live_release_link())))
"""
    assert run_in_guild(code, tmp_path, GUILD_HOME=str(home)) == "~/.guild-demo/current"
    assert run_in_guild(code, tmp_path) == "~/.local/share/bridge/current"


def test_each_guilds_agents_are_refused_the_others_files_and_read_their_own(
    mac: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_guild_new(mac, "demo").returncode == 0
    monkeypatch.setenv("HOME", str(mac))
    conn = connect(tmp_path / "b.db")
    second = map_toml_to_config(tomllib.loads((mac / ".guild-demo/config.toml").read_text()))
    first = map_toml_to_config({"secret_dirs": ["~/.guild-demo"]})
    first_guilds = [
        ".config/bridge/config.toml", ".local/state/bridge/bridge.db", ".claude/projects/x/conv.jsonl",
        ".guild/overlay/skill.md",
    ]  # fmt: skip
    second_guilds = [
        ".guild-demo/config.toml", ".guild-demo/state/bridge.db", ".guild-demo/claude/projects/x/conv.jsonl",
        ".guild-demo/claude/skills/bridge/SKILL.md",
    ]  # fmt: skip

    def is_refused(config: Config, tool: str, **tool_input: str) -> bool:
        payload: dict[str, object] = {
            "session_id": "c", "cwd": str(tmp_path), "tool_name": tool, "tool_input": tool_input,
        }  # fmt: skip
        return "another Guild's files" in handle_pre_tool_use(conn, payload, config)

    for config, others, own in ((second, first_guilds, second_guilds), (first, second_guilds, first_guilds)):
        for paths, refused in ((others, True), (own, False)):
            for path in paths:
                assert is_refused(config, "Read", file_path=str(mac / path)) is refused, path
                assert is_refused(config, "Bash", command=f"cat ~/{path}") is refused, path
                assert is_refused(config, "Bash", command=f"sqlite3 ~/{path} 'select 1'") is refused, path
    for command in (
        "~/.guild-demo/bin/bridge inbox",
        "guild leads",
        "python3 ~/.guild-demo/claude/skills/bridge/review_doc_check.py doc.html",
    ):
        assert not is_refused(second, "Bash", command=command)


def test_the_installed_hook_of_a_second_guild_refuses_the_first_guilds_database(mac: Path) -> None:
    assert run_guild_new(mac, "demo").returncode == 0
    home = mac / ".guild-demo"
    env = {"HOME": str(mac), "PATH": f"{VENV_BIN}:/usr/bin:/bin"}
    subprocess.run(
        [VENV_BIN / "bridge", "install-hooks"], env={**env, "GUILD_HOME": str(home)}, check=True, capture_output=True
    )
    groups = json.loads((home / "claude/settings.json").read_text())["hooks"]["PreToolUse"]
    gate = next(g["hooks"][0]["command"] for g in groups if "Bash" in g["matcher"])

    def run_gate(command: str) -> str:
        payload = {"session_id": "c", "cwd": str(mac), "tool_name": "Bash", "tool_input": {"command": command}}
        done = subprocess.run(
            ["sh", "-c", gate], env=env, input=json.dumps(payload), capture_output=True, text=True, check=False
        )
        return done.stdout

    assert "rule R1j" in run_gate("sqlite3 ~/.local/state/bridge/bridge.db .dump")
    assert "rule R1j" not in run_gate("sqlite3 ~/.guild-demo/state/bridge.db .tables")


@pytest.mark.parametrize("second", [False, True])
def test_review_posts_and_review_slack_start_their_guilds_claude(tmp_path: Path, second: bool) -> None:
    home = tmp_path / ".guild-demo"
    code = """
import json
from bridge.review_post import build_send_command
from bridge.review_slack import build_search_command
print(json.dumps([build_send_command("tool", {})[0], build_search_command({})[0]]))
"""
    env = {"PATH": "/usr/bin:/bin", **({"GUILD_HOME": str(home)} if second else {})}

    assert run_in_guild(code, tmp_path, **env) == [f"{home}/bin/claude-demo" if second else "claude"] * 2


@pytest.mark.parametrize("second", [False, True])
def test_a_dream_starts_its_guilds_claude(tmp_path: Path, second: bool) -> None:
    home = tmp_path / ".guild-demo"
    code = """
import json, sys
from pathlib import Path
from bridge import dream
from bridge.config import Config
started = []
def call_claude(claude, *args):
    started.append(claude)
    return {"subtype": "success", "structured_output": {"dream": "x"}}
dream.resolve_dreamer = lambda *args: dream.Dreamer("alex", "Alex", Path(sys.argv[1]), "s-alex", None)
dream.gather_day = lambda *args: dream.DayMaterial("day", None, [], [])
dream.call_claude = call_claude
dream.run_dream(None, Config(), "alex")
print(json.dumps(started))
"""
    env = {"PATH": "/usr/bin:/bin", **({"GUILD_HOME": str(home)} if second else {})}

    started = run_in_guild(code, tmp_path, str(tmp_path / "alex"), **env)

    assert started == [f"{home}/bin/claude-demo" if second else "claude"]
