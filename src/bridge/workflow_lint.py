import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import PurePosixPath

from bridge.empty_files import EMPTY_TREE, run_git
from bridge.guard import HostCheckout, Target

# The whole guard hook has 5 s; a lint past this passes so the checks after it still answer.
LINT_TIMEOUT_S = 2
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
            diff = run_git(
                directory,
                "diff",
                "--name-only",
                "-z",
                "--no-renames",
                "--no-relative",
                "--diff-filter=AM",
                base,
                revision,
            )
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
    """actionlint runs inside the whole .github folder as pushed, with an empty .git beside it so it takes the folder
    for a project and reads its config; a local action outside .github is not checked."""
    if shutil.which("actionlint") is None:
        print("bridge: actionlint is not installed here, so the push's workflow files are not checked", file=sys.stderr)
        return None
    # git archive run in a subfolder keeps only that subfolder.
    top = run_git(directory, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    try:
        archive = subprocess.run(
            ["git", "-C", top.strip(), "archive", revision, ".github"],
            capture_output=True,
            timeout=LINT_TIMEOUT_S,
            check=False,
        )
        if archive.returncode != 0:
            return None
        with tempfile.TemporaryDirectory() as scratch:
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                tar.extractall(scratch, filter="data")
            os.mkdir(os.path.join(scratch, ".git"))
            done = subprocess.run(
                ["actionlint", "-no-color", *paths], cwd=scratch, capture_output=True, text=True,
                timeout=LINT_TIMEOUT_S, check=False,
            )  # fmt: skip
    except subprocess.TimeoutExpired:
        print(
            f"bridge: actionlint took over {LINT_TIMEOUT_S}s, so the push's workflow files are not checked",
            file=sys.stderr,
        )
        return None
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        return None
    if done.returncode == 0:
        return None
    return "\n".join((done.stdout or done.stderr).strip().splitlines()[:SHOWN_LINES])


def find_host_workflow_lint_errors(targets: list[Target], checkouts: tuple[HostCheckout, ...]) -> str | None:
    """What gbridge's actionlint said of the host checkout's current branch, for a push of that branch."""
    for target in targets:
        if target.action != "git push" or target.pushed is None:
            continue
        directory, revision = target.pushed
        for checkout in checkouts:
            if (
                os.path.normpath(checkout.directory) == os.path.normpath(directory)
                and checkout.facts.branch == revision
                and checkout.workflow_lint
            ):
                return checkout.workflow_lint
    return None
