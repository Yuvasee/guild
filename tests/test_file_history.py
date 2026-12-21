import json
import os
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from bridge import file_history
from bridge.config import Config
from bridge.db import connect
from bridge.file_history import MAX_CHARS, find_first_touch_history
from bridge.hooks import run_file_history_hook
from bridge.install import convert_file_history_to_command

CONFIG = Config(issue_prefixes=("ABC",))


def git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Ann", "GIT_COMMITTER_NAME": "Ann", "GIT_AUTHOR_EMAIL": "ann@example.com",
           "GIT_COMMITTER_EMAIL": "ann@example.com", "GIT_CONFIG_GLOBAL": "/dev/null"}  # fmt: skip
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def commit_file(repo: Path, name: str, text: str, subject: str) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-m", subject)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    return path


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return connect(tmp_path / "bridge.db")


def history_of(conn: sqlite3.Connection, path: Path, session: str = "s1", config: Config = CONFIG) -> str | None:
    return find_first_touch_history(conn, config, session, str(path))[0]


def test_first_touch_adds_commits_and_refs_and_second_is_silent(repo: Path, conn: sqlite3.Connection) -> None:
    commit_file(repo, "a.py", "1", "first version (#12)")
    commit_file(repo, "a.py", "2", "ABC-7 fix the edge")

    text = history_of(conn, repo / "a.py")

    assert text is not None
    assert text.count("\n- ") == 2
    assert "Ann: ABC-7 fix the edge" in text
    assert text.splitlines()[-1] == "Refs: ABC-7, #12"
    assert history_of(conn, repo / "a.py") is None
    assert history_of(conn, repo / "a.py", session="s2") is not None


def test_a_file_with_one_commit_is_silent_and_not_marked(repo: Path, conn: sqlite3.Connection) -> None:
    commit_file(repo, "a.py", "1", "first")

    assert history_of(conn, repo / "a.py") is None
    commit_file(repo, "a.py", "2", "second")
    assert history_of(conn, repo / "a.py") is not None


def test_an_untracked_file_is_silent(repo: Path, conn: sqlite3.Connection) -> None:
    commit_file(repo, "a.py", "1", "first")
    (repo / "new.py").write_text("x")

    assert history_of(conn, repo / "new.py") is None


@pytest.mark.parametrize(
    "name",
    [
        "uv.lock",
        "Cargo.lock",
        "package-lock.json",
        "node_modules/x.js",
        ".venv/x.py",
        "vendor/x.go",
        "dist/x.js",
        "api.gen.ts",
        ".test_durations",
    ],
)
def test_generated_files_are_silent(repo: Path, conn: sqlite3.Connection, name: str) -> None:
    commit_file(repo, name, "1", "one")
    commit_file(repo, name, "2", "two")

    assert history_of(conn, repo / name, config=replace(CONFIG, review_generated_files=("*.gen.ts",))) is None


def test_a_path_outside_git_is_silent(tmp_path: Path, conn: sqlite3.Connection) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "a.py").write_text("x")

    assert history_of(conn, tmp_path / "plain" / "a.py") is None
    assert history_of(conn, tmp_path / "missing" / "a.py") is None


def test_a_path_under_the_claude_directory_is_silent(
    repo: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(repo))
    commit_file(repo, ".claude/a.md", "1", "one")
    commit_file(repo, ".claude/a.md", "2", "two")

    assert history_of(conn, repo / ".claude" / "a.md") is None


def test_the_cap_holds_and_cuts_subjects_first(repo: Path, conn: sqlite3.Connection) -> None:
    for n in range(10):
        commit_file(repo, "a.py", str(n), f"change {n} " + "word " * 80)

    text = history_of(conn, repo / "a.py")

    assert text is not None
    assert len(text) <= MAX_CHARS
    assert text.count("\n- ") == 8
    assert "change 9" in text


def test_a_git_timeout_is_silent(repo: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_file(repo, "a.py", "1", "one")
    commit_file(repo, "a.py", "2", "two")

    def slow(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired("git", 1.5)

    monkeypatch.setattr(file_history.subprocess, "run", slow)

    assert history_of(conn, repo / "a.py") is None


def raise_missing(*args: object, **kwargs: object) -> object:
    raise FileNotFoundError


def test_a_git_failure_is_silent(repo: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_file(repo, "a.py", "1", "one")
    commit_file(repo, "a.py", "2", "two")
    monkeypatch.setattr(file_history.subprocess, "run", raise_missing)

    assert history_of(conn, repo / "a.py") is None


def run_hook(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, payload: dict[str, object],
    enabled: bool,
) -> str:  # fmt: skip
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "config.toml").write_text(f"file_history_on_first_touch = {str(enabled).lower()}\n")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(state))
    monkeypatch.setenv("BRIDGE_CONFIG", str(state / "config.toml"))
    monkeypatch.setattr("sys.stdin.read", lambda: json.dumps(payload), raising=False)
    assert run_file_history_hook() == 0
    return capsys.readouterr().out


def test_the_hook_adds_context_once_and_only_when_on(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_file(repo, "a.py", "1", "one")
    commit_file(repo, "a.py", "2", "two")
    payload: dict[str, object] = {
        "session_id": "s1",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "a.py")},
    }

    assert run_hook(monkeypatch, capsys, tmp_path, payload, enabled=False) == ""
    out = json.loads(run_hook(monkeypatch, capsys, tmp_path, payload, enabled=True))
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "two" in out["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert run_hook(monkeypatch, capsys, tmp_path, payload, enabled=True) == ""
    assert run_hook(monkeypatch, capsys, tmp_path, {**payload, "tool_name": "Bash"}, enabled=True) == ""


def test_the_shell_gate_starts_the_hook_once_per_session_and_file(tmp_path: Path) -> None:
    hook = tmp_path / "bridge-hook"
    hook.write_text(
        '#!/bin/sh\ncat > /dev/null\necho run >> "$COUNT"\nmkdir -p "$(dirname "$BRIDGE_FILE_HISTORY_MARKER")"\n'
        'touch "$BRIDGE_FILE_HISTORY_MARKER"\n'
    )
    hook.chmod(0o755)
    count = tmp_path / "count"
    command = convert_file_history_to_command(str(hook))

    def touch(session: str, file_path: str) -> None:
        payload = json.dumps({"session_id": session, "tool_name": "Read", "tool_input": {"file_path": file_path}})
        env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path), "COUNT": str(count), "BRIDGE_STATE_DIR": str(tmp_path)}
        subprocess.run(["sh", "-c", command], input=payload, text=True, env=env, check=True)

    touch("s1", "/r/a.py")
    touch("s1", "/r/a.py")
    assert count.read_text().count("run") == 1
    touch("s1", "/r/b.py")
    touch("s2", "/r/a.py")
    assert count.read_text().count("run") == 3


@pytest.mark.parametrize("settled", [True, False])
def test_the_hook_marks_settled_files_only(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settled: bool
) -> None:
    name = "a.py" if settled else "b.py"
    commit_file(repo, "a.py", "1", "one")
    commit_file(repo, "a.py", "2", "two")
    commit_file(repo, "b.py", "1", "one")
    marker = tmp_path / "marks" / "m"
    monkeypatch.setenv("BRIDGE_FILE_HISTORY_MARKER", str(marker))
    payload: dict[str, object] = {
        "session_id": "s1",
        "tool_name": "Read",
        "tool_input": {"file_path": str(repo / name)},
    }

    run_hook(monkeypatch, capsys, tmp_path, payload, enabled=True)

    assert marker.exists() is settled
