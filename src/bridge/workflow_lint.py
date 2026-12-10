import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter
from pathlib import PurePosixPath

from bridge.empty_files import EMPTY_TREE, run_git
from bridge.guard import HostCheckout, Target

# For the whole lint, its git archives and actionlint runs together. The guard hook has 5 s; a lint past this
# passes so the checks after it still answer.
LINT_TIMEOUT_S = 4
SHOWN_LINES = 8


def find_workflow_lint_errors(targets: list[Target]) -> str | None:
    """actionlint's findings on the workflow files a push changes that its base revisions do not have; None when there
    are none, when no workflow file changed, or when actionlint is not installed."""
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
        if changed and (errors := _run_actionlint(directory, revision, bases, sorted(changed))):
            return errors
    return None


def map_workflow_lint_errors_to_denial(errors: str) -> str:
    return f"bridge: actionlint refuses the workflow files this push changes; CI would run nothing from them.\n{errors}"


def _is_workflow_file(path: str) -> bool:
    file = PurePosixPath(path)
    return file.parent == PurePosixPath(".github/workflows") and file.suffix in (".yml", ".yaml")


def _run_actionlint(directory: str, revision: str, bases: list[str], paths: list[str]) -> str | None:
    """actionlint on the pushed files, then, only when it finds something, on the same files at each base."""
    if shutil.which("actionlint") is None:
        print("bridge: actionlint is not installed here, so the push's workflow files are not checked", file=sys.stderr)
        return None
    # git archive run in a subfolder keeps only that subfolder.
    top = run_git(directory, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as scratch:
            deadline = time.monotonic() + LINT_TIMEOUT_S
            pushed_findings = _lint_tree(top.strip(), revision, paths, os.path.join(scratch, "pushed"), deadline)
            if isinstance(pushed_findings, str):
                return "\n".join(pushed_findings.splitlines()[:SHOWN_LINES])
            if not pushed_findings:
                return None
            base_runs = [_lint_tree(top.strip(), base, paths, os.path.join(scratch, f"base{i}"), deadline)
                         for i, base in enumerate(bases)]  # fmt: skip
    except subprocess.TimeoutExpired:
        print(
            f"bridge: actionlint took over {LINT_TIMEOUT_S}s, so the push's workflow files are not checked",
            file=sys.stderr,
        )
        return None
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        return None
    new_errors, old_count = map_findings_to_new_errors(
        pushed_findings, [run for run in base_runs if isinstance(run, list)]
    )
    if old_count:
        print(f"bridge: actionlint findings the push's base already has, not refused: {old_count}", file=sys.stderr)
    return "\n".join(new_errors[:SHOWN_LINES]) or None


def _lint_tree(
    top: str, tree: str, paths: list[str], folder: str, deadline: float
) -> list[dict[str, object]] | str | None:
    """actionlint's findings on those of the paths the tree has, run in its .github folder beside an empty .git so
    actionlint takes it for a project and reads its config; actionlint's error when it fails, None without .github.
    A local action outside .github is not checked."""
    archive = subprocess.run(
        ["git", "-C", top, "archive", tree, ".github"],
        capture_output=True,
        timeout=max(deadline - time.monotonic(), 0.01),
        check=False,
    )
    if archive.returncode != 0:
        return None
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(folder, filter="data")
    os.mkdir(os.path.join(folder, ".git"))
    present = [path for path in paths if os.path.isfile(os.path.join(folder, path))]
    if not present:
        return []
    done = subprocess.run(
        ["actionlint", "-format", "{{json .}}", *present], cwd=folder, capture_output=True, text=True,
        timeout=max(deadline - time.monotonic(), 0.01), check=False,
    )  # fmt: skip
    if done.returncode == 0:
        return []
    try:
        return json.loads(done.stdout)
    except ValueError:
        return done.stderr.strip() or f"actionlint failed with exit code {done.returncode}"


def map_findings_to_new_errors(
    pushed_findings: list[dict[str, object]], base_runs: list[list[dict[str, object]]]
) -> tuple[list[str], int]:
    """The pushed findings that no base has as many of, compared by file, kind and message without line numbers since
    lines shift; also how many pushed findings a base already had."""
    base_counts: Counter[tuple[str, str, str]] = Counter()
    for run in base_runs:
        base_counts |= Counter(map(_map_finding_to_key, run))
    new_errors: list[str] = []
    old_count = 0
    for finding in pushed_findings:
        key = _map_finding_to_key(finding)
        if base_counts[key] > 0:
            base_counts[key] -= 1
            old_count += 1
        else:
            new_errors.append(f"{key[0]}:{finding['line']}:{finding['column']}: {finding['message']} [{key[1]}]")
    return new_errors, old_count


def _map_finding_to_key(finding: dict[str, object]) -> tuple[str, str, str]:
    # Line numbers inside a message: shellcheck's "SC2086:info:26:24:", pyflakes' "script: 1:1:" and "from line 3",
    # and "line:5, column:7".
    # A missing local workflow's message holds the scratch folder's path, which differs between pushed and base.
    message = re.sub(r"\b\d+:\d+:|\b(?:line|col|column):?\s*\d+|\S*/(?:pushed|base\d+)/", ":", str(finding["message"]))
    return str(finding["filepath"]), str(finding["kind"]), message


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
