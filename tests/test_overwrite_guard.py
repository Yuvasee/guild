import json
import subprocess
from pathlib import Path

import pytest

from bridge import codex_reads, gbridge
from bridge.codex_reads import find_overwrite_refusal
from bridge.gbridge import may_need_guard
from bridge.guard import make_host_repo_reader
from bridge.install import convert_event_to_command, list_guard_globs
from bridge.worker_api import map_json_to_host_checkouts


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (root / "f.txt").write_text("one\n")
    (root / "clean.txt").write_text("one\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    (root / "f.txt").write_text("edited\n")
    return root


REFUSED = [
    "git checkout HEAD -- f.txt",
    "git checkout -- f.txt",
    "git checkout -q .",
    "git checkout --ours f.txt",
    "git checkout ./f.txt",
    "git checkout sub/",
    "git checkout main",
    "git checkout --detach HEAD",
    "echo x; git checkout HEAD -- clean.txt",
    "ls | git checkout HEAD -- f.txt",
    "git checkout HEAD -- f.txt > /dev/null 2>&1",
    "git restore f.txt",
    "git restore '*.txt'",
    "git restore -",
    "git restore -s HEAD -- f.txt",
    "git restore --staged --worktree f.txt",
    "git restore -W f.txt",
]
PASSED = [
    "git checkout -b x",
    "git checkout -B x main",
    "git switch main",
    "git restore --staged f.txt",
    "git restore -S f.txt",
    "git restore --help f.txt",
]


@pytest.mark.parametrize("command", REFUSED)
def test_overwriting_in_a_repo_with_uncommitted_changes_is_refused_naming_the_files(repo: Path, command: str) -> None:
    refusal = find_overwrite_refusal(command, str(repo))
    assert refusal and "f.txt" in refusal and "git switch" in refusal


@pytest.mark.parametrize("command", PASSED)
def test_a_new_branch_a_switch_or_staging_only_passes(repo: Path, command: str) -> None:
    assert find_overwrite_refusal(command, str(repo)) is None


def test_a_git_c_or_cd_path_is_followed(repo: Path) -> None:
    (repo / "sub").mkdir()
    assert find_overwrite_refusal(f"git -C {repo} restore x", "/") is not None
    assert find_overwrite_refusal(f"cd {repo} && git checkout main", "/") is not None
    assert find_overwrite_refusal("git -C sub checkout f.txt", str(repo)) is not None


def test_a_clean_repo_or_no_repo_passes(repo: Path, tmp_path: Path) -> None:
    (repo / "f.txt").write_text("one\n")
    assert find_overwrite_refusal("git checkout main", str(repo)) is None
    assert find_overwrite_refusal("git restore f.txt", str(tmp_path)) is None


def test_a_failing_git_passes_and_a_spent_budget_launches_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    def hang(*args: object, **kwargs: object) -> None:
        calls.append(args)
        raise subprocess.TimeoutExpired("git", 2)

    monkeypatch.setattr(subprocess, "run", hang)
    assert find_overwrite_refusal("git restore f.txt; git -C /tmp restore g", str(repo)) is None
    assert len(calls) == 2
    monkeypatch.setattr(codex_reads, "_OVERWRITE_BUDGET_S", 0)
    assert find_overwrite_refusal("git restore f.txt", str(repo)) is None
    assert len(calls) == 2


@pytest.mark.parametrize(
    "command",
    ["git restore f.txt", "git checkout HEAD -- f.txt", "git checkout -q .", "git checkout --detach HEAD~1"],
)
def test_the_hook_gate_and_a_hosts_globs_start_the_guard_for_it(tmp_path: Path, command: str) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"
    assert may_need_guard(list_guard_globs(), command)


@pytest.mark.parametrize(
    ("command", "refused"),
    [(c, True) for c in REFUSED[:3] + REFUSED[11:13]] + [(c, False) for c in PASSED[:2] + PASSED[3:5]],
)
def test_a_host_workers_changes_are_read_from_what_its_gbridge_reported(
    repo: Path, tmp_path: Path, command: str, refused: bool
) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
    (repo / "f.txt").write_text("one\n")
    home = tmp_path / "home"
    home.mkdir()
    reported = gbridge.read_guard_checkouts(home, command, str(repo))
    reader = make_host_repo_reader(map_json_to_host_checkouts(reported, None, str(repo)), (str(tmp_path),), "/home/dev")

    assert (find_overwrite_refusal(command, str(repo), reader) is not None) is refused
    assert find_overwrite_refusal(command, "/no/such/dir", reader) is None
