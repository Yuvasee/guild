import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import PurePosixPath

from bridge.empty_files import EMPTY_TREE, run_git
from bridge.guard import HostCheckout, Target

# The whole guard hook has 5 s; a lint past this passes so the checks after it still answer.
LINT_TIMEOUT_S = 2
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
    """One actionlint call over the pushed .github folder and each base's, each in its own folder beside an empty .git
    so actionlint takes it for a project and reads its config; a local action outside .github is not checked."""
    if shutil.which("actionlint") is None:
        print("bridge: actionlint is not installed here, so the push's workflow files are not checked", file=sys.stderr)
        return None
    # git archive run in a subfolder keeps only that subfolder.
    top = run_git(directory, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as scratch:
            files: list[str] = []
            for folder, tree in [("pushed", revision), *((f"base{i}", base) for i, base in enumerate(bases))]:
                archive = subprocess.run(
                    ["git", "-C", top.strip(), "archive", tree, ".github"],
                    capture_output=True,
                    timeout=LINT_TIMEOUT_S,
                    check=False,
                )
                if archive.returncode != 0:
                    if folder == "pushed":
                        return None
                    continue
                with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                    tar.extractall(os.path.join(scratch, folder), filter="data")
                os.mkdir(os.path.join(scratch, folder, ".git"))
                files += [f"{folder}/{path}" for path in paths if os.path.isfile(os.path.join(scratch, folder, path))]
            done = subprocess.run(
                ["actionlint", "-format", "{{json .}}", *files], cwd=scratch, capture_output=True, text=True,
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
    try:
        findings = json.loads(done.stdout)
    except ValueError:
        return "\n".join(done.stderr.strip().splitlines()[:SHOWN_LINES])
    new_errors, old_count = map_findings_to_new_errors(findings)
    if old_count:
        print(f"bridge: actionlint findings the push's base already has, not refused: {old_count}", file=sys.stderr)
    return "\n".join(new_errors[:SHOWN_LINES]) or None


def map_findings_to_new_errors(findings: list[dict[str, object]]) -> tuple[list[str], int]:
    """The pushed folder's findings that no base folder has as many of, compared by file, kind and message without
    line numbers since lines shift; also how many pushed findings the bases already had."""
    keys = [(folder, path, str(finding["kind"]), _drop_line_numbers(str(finding["message"])))
            for finding in findings for folder, _, path in [str(finding["filepath"]).partition("/")]]  # fmt: skip
    base_counts: Counter[tuple[str, str, str]] = Counter()
    for folder in {key[0] for key in keys} - {"pushed"}:
        base_counts |= Counter(key[1:] for key in keys if key[0] == folder)
    new_errors: list[str] = []
    old_count = 0
    for (folder, path, kind, message), finding in zip(keys, findings, strict=True):
        if folder != "pushed":
            continue
        if base_counts[(path, kind, message)] > 0:
            base_counts[(path, kind, message)] -= 1
            old_count += 1
        else:
            new_errors.append(f"{path}:{finding['line']}:{finding['column']}: {finding['message']} [{kind}]")
    return new_errors, old_count


def _drop_line_numbers(message: str) -> str:
    # shellcheck puts the line inside the run script in its message ("SC2086:info:26:24:"); a missing local workflow's
    # message holds the scratch folder's path, which differs between the pushed and base folders.
    return re.sub(r":\d+:\d+:|line:\d+,col:\d+|\S*/(?:pushed|base\d+)/", ":", message)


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
