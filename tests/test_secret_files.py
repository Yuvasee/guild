import json
import subprocess
from pathlib import Path

import pytest

from bridge.config import Config
from bridge.db import connect
from bridge.gbridge import may_need_guard
from bridge.guard import make_host_repo_reader
from bridge.hooks import handle_pre_tool_use
from bridge.install import convert_event_to_command, install_hooks, list_guard_globs
from bridge.secret_files import find_secret_read_refusal

VAULT = ("~/vault",)
HOME = "/home/dev"


def refusal(command: str, cwd: str = "/work", secret_dirs: tuple[str, ...] = VAULT) -> str | None:
    return find_secret_read_refusal(secret_dirs, "Bash", {"command": command}, cwd, HOME)


REFUSED = [
    "cat ~/vault/api-key",
    "less ~/vault/api-key",
    "more ~/vault/api-key",
    "head -n 1 ~/vault/api-key",
    "tail -c 4 ~/vault/api-key",
    "sed 's/=.*/=***/' ~/vault/api-key",
    "sed -n 1p ~/vault/api-key | tr -d x",
    "awk -F= '{print $1}' ~/vault/api-key",
    "cut -d= -f1 ~/vault/api-key",
    "grep TOKEN ~/vault/api-key",
    "grep -n TOKEN ~/vault/api-key",
    "grep -rh TOKEN ~/vault",
    "rg TOKEN ~/vault/api-key",
    "rg -L TOKEN ~/vault/api-key",
    "xxd ~/vault/api-key",
    "od -c ~/vault/api-key",
    "strings ~/vault/api-key",
    "base64 ~/vault/api-key",
    "sqlite3 ~/vault/keys.db 'select * from keys'",
    "sqlite3 -readonly 'file:/home/dev/vault/keys.db?mode=ro' .dump",
    "cd ~/vault && sqlite3 keys.db .dump",
    "cat < ~/vault/api-key",
    "tee /dev/null < ~/vault/api-key",
    "cat ~/vault/*",
    "FOO=1 head ~/vault/api-key",
    "cat $HOME/vault/api-key",
    'cat "${HOME}/vault/api-key"',
    "cat /home/dev/vault/api-key",
    "cd ~/vault && cat api-key",
    "cd $HOME && sed -n 1p vault/api-key",
    "cd /home/dev/vault; grep KEY api-key",
    "echo ok; cat ~/vault/api-key",
    "grep -e -c ~/vault/api-key",
    "grep -- -c ~/vault/api-key",
    "bash -c 'cat ~/vault/api-key'",
    "cd ~/vault && sh -c 'head api-key'",
    "cd -P ~/vault && cat api-key",
]


@pytest.mark.parametrize("command", REFUSED)
def test_a_command_printing_a_secret_file_is_refused(command: str) -> None:
    found = refusal(command)

    assert found is not None and found.startswith("bridge rule R1j: Never read secret values, even filtered.")


def test_a_relative_path_counts_when_the_session_already_runs_inside_the_directory() -> None:
    assert refusal("cat api-key", cwd="/home/dev/vault") is not None
    assert refusal("cat ../vault/api-key", cwd="/home/dev/other") is not None
    assert refusal("cd -- /work; cat api-key", cwd="/home/dev/vault") is None


ALLOWED = [
    "ls ~/vault",
    "ls -la ~/vault/api-key",
    "stat ~/vault/api-key",
    "wc -c ~/vault/api-key",
    "test -f ~/vault/api-key",
    "source ~/vault/api-key",
    ". ~/vault/api-key",
    "set -a; source ~/vault/api-key; set +a; deploy",
    "grep -c TOKEN ~/vault/api-key",
    "grep -o '^[A-Z_]*=' ~/vault/api-key",
    "grep -l TOKEN ~/vault/*",
    "grep -rl TOKEN ~/vault",
    "grep -L TOKEN ~/vault/*",
    "grep -q TOKEN ~/vault/api-key && echo found",
    "grep --count TOKEN ~/vault/api-key",
    "grep --files-with-matches TOKEN ~/vault/api-key",
    "rg -l TOKEN ~/vault",
    "rg -c TOKEN ~/vault",
    "cp ~/vault/api-key /tmp/backup",
    "cat ~/vaulted/notes",
    "sqlite3 ~/notes.db 'select 1'",
    "cat ~/notes/vault",
    "cat ~other/vault/api-key",
    "cd ~/vault && ls",
    "cd ~/vault; cd /work; cat api-key",
    "cd $DIR && cat api-key",
    "echo ~/vault/api-key",
    "bash -c 'ls ~/vault'",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_names_counts_and_loading_into_the_shell_pass(command: str) -> None:
    assert refusal(command) is None


@pytest.mark.parametrize("command", REFUSED)
def test_with_no_secret_dirs_nothing_is_refused(command: str) -> None:
    assert refusal(command, secret_dirs=()) is None


def test_on_a_worker_host_the_tilde_is_the_hosts_home() -> None:
    assert find_secret_read_refusal(VAULT, "Bash", {"command": "cat ~/vault/k"}, "/w", "/srv/host") is not None
    assert find_secret_read_refusal(VAULT, "Bash", {"command": "cat /home/dev/vault/k"}, "/w", "/srv/host") is None


def test_the_read_tool_on_a_file_in_a_secret_directory_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", HOME)

    assert find_secret_read_refusal(VAULT, "Read", {"file_path": f"{HOME}/vault/api-key"}, "/w") is not None
    assert find_secret_read_refusal(VAULT, "Read", {"file_path": f"{HOME}/notes.md"}, "/w") is None
    assert find_secret_read_refusal((), "Read", {"file_path": f"{HOME}/vault/api-key"}, "/w") is None


def test_the_grep_tool_is_refused_only_when_it_prints_lines_from_a_secret_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", HOME)
    vault = f"{HOME}/vault"

    assert find_secret_read_refusal(VAULT, "Grep", {"path": vault, "output_mode": "content"}, "/w") is not None
    assert find_secret_read_refusal(VAULT, "Grep", {"output_mode": "content"}, vault) is not None
    assert find_secret_read_refusal(VAULT, "Grep", {"path": vault}, "/w") is None
    assert find_secret_read_refusal(VAULT, "Grep", {"path": vault, "output_mode": "count"}, "/w") is None


def test_the_hook_denies_on_the_mac_and_for_a_host_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", HOME)
    conn = connect(tmp_path / "b.db")
    config = Config(secret_dirs=VAULT)
    payload: dict[str, object] = {
        "session_id": "c", "cwd": "/w", "tool_name": "Bash", "tool_input": {"command": "sed -n 1p ~/vault/k"},
    }  # fmt: skip
    host = make_host_repo_reader([], (HOME,), HOME)

    for checkout in (None, host):
        decision = json.loads(handle_pre_tool_use(conn, payload, config, checkout))["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert "rule R1j" in decision["permissionDecisionReason"]
    read: dict[str, object] = {
        "session_id": "c", "cwd": "/w", "tool_name": "Read", "tool_input": {"file_path": f"{HOME}/vault/k"},
    }  # fmt: skip
    assert "rule R1j" in handle_pre_tool_use(conn, read, config)


def test_the_hosts_gate_sends_a_command_naming_a_secret_directory() -> None:
    assert may_need_guard(list_guard_globs(VAULT), "cd ~/vault && cat k")
    assert not may_need_guard(list_guard_globs(), "cd ~/vault && cat k")


@pytest.mark.parametrize(("command", "cwd"), [("cat ~/vault/k", "/w"), ("cat k", "/home/dev/vault")])
def test_the_macs_shell_gate_starts_the_hook_for_a_secret_directory(tmp_path: Path, command: str, cwd: str) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}})

    def run(secret_dirs: tuple[str, ...]) -> str:
        return subprocess.run(
            ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse", secret_dirs)],
            input=payload,
            capture_output=True,
            text=True,
            env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
        ).stdout.strip()

    assert run(VAULT) == "started"
    assert run(()) == ""


def test_install_hooks_puts_the_secret_directories_in_the_gates(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    install_hooks(settings, "/home/u/.local/bin/bridge-hook", secret_dirs=VAULT)
    groups = json.loads(settings.read_text())["hooks"]["PreToolUse"]

    assert "*vault*" in groups[0]["hooks"][0]["command"]
    assert [g["matcher"] for g in groups][1:] == ["Read|Edit|Write|MultiEdit", "Read|Grep"]
    install_hooks(settings, "/home/u/.local/bin/bridge-hook")
    assert [g.get("matcher") for g in json.loads(settings.read_text())["hooks"]["PreToolUse"]][1:] == [
        "Read|Edit|Write|MultiEdit"
    ]


@pytest.mark.parametrize(("path", "started"), [("/h/vault/k", True), ("/h/notes/.env", False)])
def test_the_read_gate_starts_the_hook_only_for_a_secret_directory(tmp_path: Path, path: str, started: bool) -> None:
    hook = tmp_path / "bridge-hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    settings = tmp_path / "settings.json"
    install_hooks(settings, str(hook), secret_dirs=VAULT)
    gate = json.loads(settings.read_text())["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]
    payload = json.dumps({"cwd": "/w", "tool_name": "Read", "tool_input": {"file_path": path}})
    env = {"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}

    done = subprocess.run(["sh", "-c", gate], input=payload, capture_output=True, text=True, env=env)

    assert done.stdout.strip() == ("started" if started else "")
