"""The recent commits of a file, given to the model the first time a session reads or edits it."""

import fnmatch
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from bridge.config import Config, claude_config_dir
from bridge.review_doc_check import REVIEW_LOCKFILES

FILE_HISTORY_TOOLS = frozenset({"Read", "Edit", "Write", "MultiEdit"})
COMMIT_LIMIT = 8
MIN_COMMITS = 2
MAX_CHARS = 1600
GIT_TIMEOUT_S = 1.5
_SKIPPED_NAMES = (*REVIEW_LOCKFILES, "*.lock", "package-lock.json", ".test_durations", "*.durations")
_SKIPPED_DIRECTORIES = frozenset({"node_modules", ".venv", "vendor", "dist"})
_PR_RE = re.compile(r"(?<![\w&])#(\d+)\b")
_SUBJECT_MIN_CHARS = 20


def find_first_touch_history(
    conn: sqlite3.Connection, config: Config, session: str, file_path: str
) -> tuple[str | None, bool]:
    """(the history block for a file the session has not touched yet, whether this file is settled). Settled: the
    hook has nothing more to say about the file this session (added, seen, skipped name, outside git), so the shell
    gate may stop starting Python for it. Not settled: a git failure or timeout, or a file with under 2 commits."""
    if not session or not os.path.isabs(file_path):
        return None, True
    path = Path(file_path)
    if _is_skipped(path, config):
        return None, True
    deadline = time.monotonic() + GIT_TIMEOUT_S
    top = _run_git(path.parent, ["rev-parse", "--show-toplevel"], deadline)
    if top is None:
        return None, False
    if not top:
        return None, True
    relative = os.path.relpath(os.path.join(os.path.realpath(path.parent), path.name), os.path.realpath(top.strip()))
    log = _run_git(
        path.parent,
        ["log", "--follow", "-n", str(COMMIT_LIMIT), "--format=%h%x09%as%x09%an%x09%s", "--", path.name],
        deadline,
    )
    rows = [line.split("\t", 3) for line in (log or "").splitlines()]
    commits = [(sha, day, author, subject) for sha, day, author, subject in (r for r in rows if len(r) == 4)]
    if len(commits) < MIN_COMMITS:
        return None, False
    if not _take_first_touch(conn, session, relative):
        return None, True
    return map_commits_to_text(relative, commits, config), True


def map_commits_to_text(relative: str, commits: list[tuple[str, str, str, str]], config: Config) -> str:
    """Commit lines then one line of the PR numbers and issue keys their subjects name, within MAX_CHARS: subjects
    are cut first, then the oldest commits go."""
    refs = _list_refs([subject for *_, subject in commits], config)
    footer = f"Refs: {', '.join(refs)}" if refs else ""
    header = f"Last commits that touched {relative} (read before changing it):"
    kept = list(commits)
    while True:
        fixed = sum(len(f"- {sha} {day} {author}: ") + 1 for sha, day, author, _ in kept)
        room = MAX_CHARS - len(header) - len(footer) - 2 - fixed
        if room >= _SUBJECT_MIN_CHARS * len(kept) or len(kept) <= 1:
            break
        kept.pop()
    each = max(room // len(kept), 0)
    lines = [f"- {sha} {day} {author}: {subject[:each]}" for sha, day, author, subject in kept]
    text = "\n".join([header, *lines, *([footer] if footer else [])])
    return text[:MAX_CHARS]


def _list_refs(subjects: list[str], config: Config) -> list[str]:
    refs: list[str] = []
    for subject in subjects:
        refs += [f"#{n}" for n in _PR_RE.findall(subject)]
        for prefix in config.issue_prefixes:
            refs += re.findall(rf"\b{re.escape(prefix)}-?\d+\b", subject)
    return list(dict.fromkeys(refs))


def _is_skipped(path: Path, config: Config) -> bool:
    if path.is_relative_to(claude_config_dir()):
        return True
    if _SKIPPED_DIRECTORIES.intersection(path.parts):
        return True
    return any(fnmatch.fnmatch(path.name, glob) for glob in (*_SKIPPED_NAMES, *config.review_generated_files))


def _run_git(directory: Path, args: list[str], deadline: float) -> str | None:
    """Git's output; "" when git says no (not a repository); None when it could not answer in time."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    if not directory.is_dir():
        return ""
    try:
        done = subprocess.run(
            ["git", "-C", str(directory), *args], capture_output=True, text=True, timeout=left, check=False
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return done.stdout if done.returncode == 0 else ""


def _take_first_touch(conn: sqlite3.Connection, session: str, relative: str) -> bool:
    """No while the database is busy: a later touch brings it."""
    try:
        added = conn.execute(
            "INSERT OR IGNORE INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)",
            (f"file-history:{session}:{relative}", time.time_ns() // 1_000_000),
        )
    except sqlite3.OperationalError:
        return False
    return added.rowcount == 1
