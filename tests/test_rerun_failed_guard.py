import json
import subprocess
from pathlib import Path

import pytest

from bridge.config import Config, load_config
from bridge.gbridge import may_need_guard
from bridge.gitinfo import RepoFacts
from bridge.hooks import find_rerun_failed_refusal, find_rule_refusal
from bridge.install import convert_event_to_command, list_guard_globs

MESSAGE = "Rerun the whole run: CI removes the PR sandbox when a run ends."
REFUSALS = {"Acme/Widgets": MESSAGE}
CHECKOUTS = {"/src/widgets": "acme/widgets", "/src/gadgets": "acme/gadgets"}


def read_repo(directory: str) -> RepoFacts | None:
    repo = CHECKOUTS.get(directory)
    return RepoFacts(directory, "main", {"origin": repo}) if repo else None


def find_refusal(command: str, cwd: str | None = "/src/widgets", env: dict[str, str] | None = None) -> str | None:
    return find_rerun_failed_refusal(command, cwd, REFUSALS, read_repo, env or {})


@pytest.mark.parametrize(
    ("command", "cwd"),
    [
        ("gh run rerun 123 --failed", "/src/widgets"),
        ("gh run rerun 123 --job 456", "/src/widgets"),
        ("gh run rerun 123 --job=456", "/src/widgets"),
        ("gh run rerun -j456", "/src/widgets"),
        ("gh run rerun 123 --failed=true --debug", "/src/widgets"),
        ("gh run rerun 123 --failed -R acme/widgets", "/src/gadgets"),
        ("gh run rerun 123 --repo=ACME/WIDGETS --failed", "/src/gadgets"),
        ("gh run rerun 123 -R github.com/acme/widgets --failed", None),
        ("gh run rerun 123 -R https://github.com/acme/widgets/ --failed=false --failed", None),
        ("gh run rerun 123 --failed -R GITHUB.COM/acme/widgets", None),
        ("gh run rerun 123 --failed --repo= ", "/src/widgets"),
        ("env | sort; gh run rerun 123 -j 456", "/src/widgets"),
        ("cd /src/widgets && gh run rerun 123 --failed", "/src/gadgets"),
        ("cd ../widgets; timeout 60 gh run rerun 123 --failed", "/src/gadgets"),
        ("GH_REPO=acme/widgets env gh run rerun 123 --failed", "/src/gadgets"),
        ("R=acme/widgets; gh run view 123 -R $R && gh run rerun 123 -R $R --failed", "/src/gadgets"),
        ('R=acme/widgets; gh run rerun 123 --repo="${R}" --failed', "/src/gadgets"),
        ("export R=acme/widgets; gh run rerun 123 -R $R --failed", "/src/gadgets"),
        ("GH_REPO= gh run rerun 123 --failed", "/src/widgets"),
    ],
)
def test_a_rerun_of_failed_jobs_in_a_listed_repo_is_refused_with_its_message(command: str, cwd: str | None) -> None:
    assert find_refusal(command, cwd) == MESSAGE


@pytest.mark.parametrize(
    "command",
    [
        "gh run rerun 123",
        "gh run rerun 123 --debug",
        "gh run rerun 123 --failed=false",
        "gh run rerun 123 --failed --failed=false",
        "env | sort; time; gh run rerun 123",
        "gh run rerun 123 --job=",
        "gh run rerun 123 --failed --help",
        "gh -q.j api -X DELETE repos/acme/widgets/branches/main/protection",
        "export GH_REPO=acme/gadgets; gh run rerun 123 --failed",
        "GIT_DIR=/src/gadgets/.git gh run rerun 123 --failed",
        "export GIT_DIR=/src/gadgets/.git; gh run rerun 123 --failed",
        "export GH_HOST=ghe.example.com; gh run rerun 123 --failed",
        "GH_HOST=ghe.example.com gh run rerun 123 --failed -R acme/widgets",
        "env -C /src/gadgets gh run rerun 123 --failed",
        "gh run view 123 --job 456",
        "gh run view 123 --log-failed",
        "gh run rerun 123 --failed -R acme/gadgets",
        "GH_REPO=acme/gadgets gh run rerun 123 --failed",
        "gh run rerun 123 --failed -R $REPO",
        "R=acme/gadgets; gh run rerun 123 -R $R --failed",
        "R=acme/widgets gh run rerun 123 -R $R --failed",
        "cd /src/gadgets && gh run rerun 123 --failed",
        "cd $DIR && gh run rerun 123 --failed",
        "git commit -m 'gh run rerun 123 --failed'",
        "echo a; gh run rerun 123 --failed '",
    ],
)
def test_a_whole_rerun_another_repo_or_an_unknown_repo_passes(command: str) -> None:
    assert find_refusal(command) is None


def test_the_sessions_gh_repo_names_the_repo_before_the_checkout() -> None:
    assert find_refusal("gh run rerun 1 --failed", "/src/gadgets", {"GH_REPO": "acme/widgets"}) == MESSAGE
    assert find_refusal("gh run rerun 1 --failed", env={"GH_REPO": "acme/gadgets"}) is None
    assert find_refusal("unset GH_REPO; gh run rerun 1 --failed", "/src/gadgets", {"GH_REPO": "acme/widgets"}) is None
    assert find_refusal("gh run rerun 1 --failed", env={"GIT_DIR": "/src/gadgets/.git"}) is None
    assert find_refusal("gh run rerun 1 --failed -R acme/widgets", env={"GH_HOST": "ghe.example.com"}) is None


def test_a_checkout_with_two_github_remotes_passes_since_gh_may_pick_either() -> None:
    def read_fork(directory: str) -> RepoFacts:
        return RepoFacts(directory, "main", {"origin": "acme/widgets", "upstream": "acme/gadgets"})

    assert find_rerun_failed_refusal("gh run rerun 1 --failed", "/src/fork", REFUSALS, read_fork, {}) is None


def test_the_admin_rule_still_reads_a_jq_filter_ending_in_j() -> None:
    refusal = find_rule_refusal("gh -q.j api -X DELETE repos/acme/widgets/branches/main/protection", Config())

    assert refusal is not None


def test_outside_a_checkout_with_no_repo_named_it_passes() -> None:
    assert find_refusal("gh run rerun 1 --failed", cwd="/tmp") is None
    assert find_refusal("gh run rerun 1 --failed", cwd=None) is None


def test_an_empty_config_refuses_nothing() -> None:
    assert find_rerun_failed_refusal("gh run rerun 1 --failed", "/src/widgets", {}, read_repo, {}) is None


def test_the_config_key_is_read_from_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[rerun_failed_refusals]\n"acme/widgets" = "{MESSAGE}"\n')
    monkeypatch.setenv("BRIDGE_CONFIG", str(path))

    assert dict(load_config().rerun_failed_refusals) == {"acme/widgets": MESSAGE}


def test_both_gates_start_the_guard_for_a_rerun(tmp_path: Path) -> None:
    command = "cd /src/widgets && gh run rerun 123 --failed"
    assert may_need_guard(list_guard_globs(), command), "the host's gate must start the guard for it"
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"
