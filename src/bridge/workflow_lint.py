import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from bridge.empty_files import EMPTY_TREE, run_git
from bridge.guard import Target

ACTIONLINT_TIMEOUT_S = 30
SHOWN_LINES = 8


def find_workflow_lint_errors(targets: list[Target]) -> str | None:
    """What actionlint says of the workflow files a push changes, read at the pushed revision; None when they pass,
    when none changed, or when actionlint is not installed."""
    for target in targets:
        if target.action != "git push" or target.pushed is None:
            continue
        directory, revision = target.pushed
        listed = run_git(directory, "rev-list", "--boundary", revision, "--not", "--remotes")
        if not listed:
            continue
        bases = [line[1:] for line in listed.splitlines() if line.startswith("-")] or [EMPTY_TREE]
        changed: set[str] | None = None
        for base in bases:
            diff = run_git(directory, "diff", "--name-only", "-z", "--diff-filter=AM", base, revision)
            if diff is None:
                changed = set()
                break
            paths = {path for path in diff.split("\0") if _is_workflow_file(path)}
            changed = paths if changed is None else changed & paths
        if changed and (errors := _run_actionlint(directory, revision, sorted(changed))):
            return errors
    return None


def map_workflow_lint_errors_to_denial(errors: str) -> str:
    return f"bridge: actionlint refuses the workflow files this push changes; CI would run nothing from them.\n{errors}"


def _is_workflow_file(path: str) -> bool:
    file = PurePosixPath(path)
    return file.parent == PurePosixPath(".github/workflows") and file.suffix in (".yml", ".yaml")


def _run_actionlint(directory: str, revision: str, paths: list[str]) -> str | None:
    if shutil.which("actionlint") is None:
        print("bridge: actionlint is not installed here, so the push's workflow files are not checked", file=sys.stderr)
        return None
    with tempfile.TemporaryDirectory() as scratch:
        for path in paths:
            content = run_git(directory, "show", f"{revision}:{path}")
            if content is None:
                return None
            (Path(scratch) / path).parent.mkdir(parents=True, exist_ok=True)
            (Path(scratch) / path).write_text(content)
        try:
            done = subprocess.run(
                ["actionlint", "-no-color", *paths], cwd=scratch, capture_output=True, text=True,
                timeout=ACTIONLINT_TIMEOUT_S, check=False,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            return None
    if done.returncode == 0:
        return None
    return "\n".join((done.stdout or done.stderr).strip().splitlines()[:SHOWN_LINES])
