"""The review bot's approval of a PR on the owner's direct order: no review ran, and the posted text says so."""

import json
import shlex
import sqlite3
import subprocess
from dataclasses import dataclass
from typing import Any

from bridge.agent_prefix import CLAUDE_PREFIX
from bridge.config import Config, Remote
from bridge.db import now_ms, transaction
from bridge.errors import UsageError
from bridge.host_workers import map_remote_to_ssh
from bridge.review_github import GitHubError, run_gh

POST_TIMEOUT_S = 60


@dataclass(frozen=True)
class ForcedApproval:
    url: str
    login: str
    head_oid: str
    head_after: str | None
    """The PR's head read again after the post; None when that read failed."""


def force_approve(conn: sqlite3.Connection, config: Config, ref: str, owner_said: str, by: str) -> ForcedApproval:
    if not config.review_bot_ssh:
        raise UsageError("set review_bot_ssh in the config: the ssh host where gh is logged in as the review bot")
    row = conn.execute("SELECT repo, number, closed_at FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    if row is None or row["closed_at"] is not None:
        raise UsageError(f"{ref} is not an open PR in the queue")
    path = f"repos/{row['repo']}/pulls/{int(row['number'])}"
    try:
        head_oid, is_auto_merge_on = _fetch_open_head(path)
    except GitHubError as exc:
        raise UsageError(f"nothing was posted: the PR's head could not be read ({exc})") from exc
    if is_auto_merge_on:
        raise UsageError(f"nothing was posted: {ref} has GitHub auto-merge on, so this approval could merge it")
    # Recorded before the post: an approval GitHub took whose answer got lost must never read as a review.
    with transaction(conn):
        conn.execute(
            "UPDATE review_prs SET force_approved_at = ?, force_approved_by = ?, force_approved_oid = ?, "
            "force_approved_words = ?, force_approved_url = NULL WHERE ref = ?",
            (now_ms(), by, head_oid, owner_said, ref),
        )
    url, login = _post_approval(config, path, head_oid, map_words_to_approval_body(config, owner_said, head_oid))
    with transaction(conn):
        conn.execute("UPDATE review_prs SET force_approved_url = ? WHERE ref = ?", (url, ref))
    try:
        head_after, _ = _fetch_open_head(path)
    except GitHubError:
        head_after = None
    return ForcedApproval(url, login, head_oid, head_after)


def map_words_to_approval_body(config: Config, owner_said: str, head_oid: str) -> str:
    return (
        f"{CLAUDE_PREFIX} Approved on {config.owner_name}'s direct order. This is not a {config.review_bot_name} "
        f"review: no code was reviewed for this approval.\n\n{config.owner_name_at_start}'s words: \"{owner_said}\""
        f"\n\nApproved head: {head_oid}. This approval does not merge the PR."
    )


def _fetch_open_head(path: str) -> tuple[str, bool]:
    """(head commit, whether GitHub's own auto-merge is on) of an open PR."""
    try:
        pr: Any = json.loads(run_gh(["api", path]))
        state, head_oid = str(pr["state"]), str(pr["head"]["sha"])
    except (ValueError, KeyError, TypeError) as exc:
        raise GitHubError(f"unexpected answer from GitHub: {type(exc).__name__}") from exc
    if state != "open":
        raise GitHubError(f"the PR is {state}")
    return head_oid, bool(pr.get("auto_merge"))


def _post_approval(config: Config, path: str, head_oid: str, body: str) -> tuple[str, str]:
    """(review URL, login that posted it). The review goes as JSON on ssh's stdin, so the owner's words never meet a
    shell, and commit_id pins it to the head that was read."""
    host = config.review_bot_ssh
    command = map_remote_to_ssh(
        Remote(name=host, ssh=host), shlex.join(["gh", "api", "--method", "POST", f"{path}/reviews", "--input", "-"])
    )
    review = json.dumps({"commit_id": head_oid, "event": "APPROVE", "body": body})
    unsure = "the review may or may not have been posted: look at the PR before running it again"
    try:
        done = subprocess.run(
            command, input=review, capture_output=True, text=True, timeout=POST_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UsageError(f"ssh to {host} failed ({type(exc).__name__}); {unsure}") from exc
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1][:300]
        raise UsageError(f"the approval on {host} failed: {last}; {unsure}")
    try:
        posted: Any = json.loads(done.stdout)
        return str(posted["html_url"]), str(posted["user"]["login"])
    except (ValueError, KeyError, TypeError) as exc:
        raise UsageError(f"unexpected answer from gh on {host}; {unsure}") from exc
