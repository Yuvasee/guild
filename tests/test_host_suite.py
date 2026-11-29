import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


def _run_suite_here(tmp_path: Path, parallel_exit: int) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """host-suite.sh with no worker host, its uv stubbed: the parallel run exits parallel_exit, the rerun passes."""
    checkout = tmp_path / "check out"
    subprocess.run(["git", "clone", "-q", str(REPO), str(checkout)], check=True)
    (checkout / "scripts/host-suite.sh").write_bytes((REPO / "scripts/host-suite.sh").read_bytes())
    subprocess.run(["git", *GIT_ID, "commit", "-q", "--allow-empty", "-am", "host-suite.sh"], cwd=checkout, check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=checkout, check=True, capture_output=True, text=True)
    stub = tmp_path / "bin"
    stub.mkdir()
    calls = tmp_path / "uv.log"
    # uv prints no worker host, and the parallel run fails where the serial rerun passes.
    (stub / "uv").write_text(
        "#!/bin/sh\n"
        f'echo "$PWD|$GUILD_TESTS_ON_MAC${{BRIDGE_DEPLOY_LOCKED:-}}|$1 $2 $3" >> "{calls}"\n'
        f'case "$*" in *"-n auto"*) exit {parallel_exit};; esac\n'
    )
    (stub / "uv").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("GUILD_SUITE_HOST", "BRIDGE_DEPLOY_LOCKED")}

    result = subprocess.run(
        [str(checkout / "scripts/host-suite.sh")],
        env={**env, "PATH": f"{stub}{os.pathsep}{env['PATH']}", "BRIDGE_DEPLOY_LOCKED": "1"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, sha.stdout.strip(), calls


def test_a_run_refused_before_its_tests_is_not_rerun_and_keeps_its_exit_code(tmp_path: Path) -> None:
    result, _, calls = _run_suite_here(tmp_path, 2)

    assert result.returncode == 2
    assert "host-suite: the suite did not run its tests (pytest exit 2)" in result.stdout
    assert "rerunning" not in result.stdout
    assert sum(line.endswith("|run --frozen pytest") for line in calls.read_text().splitlines()) == 1


def test_without_a_worker_host_the_suite_runs_here_on_the_commit_and_names_a_flake(tmp_path: Path) -> None:
    result, sha, calls = _run_suite_here(tmp_path, 1)
    checkout = tmp_path / "check out"

    assert result.returncode == 0, result.stderr
    assert f"host-suite: {sha} here: no worker host is set" in result.stdout
    assert "host-suite: FLAKY: the failures above passed alone" in result.stdout
    calls_made = [line.split("|") for line in calls.read_text().splitlines()]
    config, sync, *pytest_runs, typecheck = [args for _, _, args in calls_made]
    assert (config, sync, pytest_runs) == ("run --frozen --quiet", "sync --frozen --quiet", ["run --frozen pytest"] * 2)
    assert typecheck == "run --frozen pyright"
    assert "host-suite: pyright clean" in result.stdout
    runs = calls_made[1:]
    assert all(cwd.endswith("/src") and env_marks == "1" for cwd, env_marks, _ in runs), "no deploy lock mark"
    assert not Path(runs[0][0]).exists(), "the worktree is removed"
    worktrees = subprocess.run(["git", "worktree", "list"], cwd=checkout, check=True, capture_output=True, text=True)
    assert len(worktrees.stdout.splitlines()) == 1
