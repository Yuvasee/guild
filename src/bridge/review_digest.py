"""The review channel's digest of published PRs nobody has settled yet, from bridge's own records, and the one-off
backfill of the audiences of posts made before Publish recorded them."""

import json
import re
import sqlite3
from typing import Any, cast

from bridge.config import Config
from bridge.review_post import EXTERNAL, POSTED, POSTED_NO_LINK
from bridge.review_slack import (
    _PR_URL_RE,  # pyright: ignore[reportPrivateUsage]
    TOKEN,
    Fetch,
    ReadState,
    SeenPost,
    SlackError,
    build_token_fetch,
    map_ts_to_key,
    read_history,
    read_token,
    token_path,
)
from bridge.reviews import PUBLISHED, map_db_to_reviews

TITLE_MAX = 70
NO_ISSUE = "no issue"
_KEY_PREFIX_RE = re.compile(r"^[A-Z]+-\d+:\s*")
_MENTION_RE = re.compile(r"<@(\w+)>")
_DIRECT_RE = re.compile(r" - direct(?=\s|$)")
_POSTED_STATES = (POSTED, POSTED_NO_LINK, EXTERNAL)


def build_digest(conn: sqlite3.Connection, config: Config, now: int) -> str:
    """Open PRs with a post in the channel that no colleague has approved or asked changes on, by issue, a stack's
    parent first and each child 'on #N'."""
    people = {slack_id: name for name, slack_id in config.review_mention_people}
    queue = cast(list[dict[str, Any]], map_db_to_reviews(conn, config, now)["prs"])
    waiting = [pr for pr in queue if _is_unsettled(conn, config, pr)]
    groups: dict[str, list[dict[str, Any]]] = {}
    for pr in sorted(waiting, key=lambda p: (p["stack_parent"] is not None, p["first_seen_at"])):
        groups.setdefault(", ".join(pr["issue_keys"]) or NO_ISSUE, []).append(pr)
    lines: list[str] = []
    for key in sorted(groups, key=lambda k: (k == NO_ISSUE, k)):
        lines.append(f"*{key}*")
        lines.extend(_map_pr_to_line(conn, pr, people) for pr in groups[key])
    return "\n".join(lines) if lines else "Nothing waiting."


def _is_unsettled(conn: sqlite3.Connection, config: Config, pr: dict[str, Any]) -> bool:
    if pr["group"] != PUBLISHED or pr["post_state"] not in _POSTED_STATES:
        return False
    if pr["approved_by"] or pr["bot_approved"]:
        return False
    latest: dict[str, str] = {}
    for row in conn.execute(
        "SELECT author, state FROM review_comments WHERE ref = ? AND state IN ('APPROVED', 'CHANGES_REQUESTED') "
        "ORDER BY created_at",
        (pr["ref"],),
    ):
        latest[str(row["author"]).casefold()] = str(row["state"])
    me = config.review_author.casefold()
    return not any(state == "CHANGES_REQUESTED" and author != me for author, state in latest.items())


def _map_pr_to_line(conn: sqlite3.Connection, pr: dict[str, Any], people: dict[str, str]) -> str:
    row = conn.execute("SELECT post_direct, post_mentions FROM review_prs WHERE ref = ?", (pr["ref"],)).fetchone()
    title = _KEY_PREFIX_RE.sub("", " ".join(str(pr["title"]).split()))
    if len(title) > TITLE_MAX:
        title = title[: TITLE_MAX - 1].rstrip() + "…"
    stack = f" (on #{str(pr['stack_parent']).rpartition('#')[2]})" if pr["stack_parent"] else ""
    return f"<{pr['url']}|{pr['label']}> - {title}{stack} - {_map_audience_to_text(row, people)}"


def _map_audience_to_text(row: sqlite3.Row, people: dict[str, str]) -> str:
    if row["post_mentions"] is None:
        return "audience unknown"
    names = [f"@{people.get(i, i)}" for i in json.loads(str(row["post_mentions"]))]
    parts = (["direct"] if row["post_direct"] else []) + names
    return " ".join(parts) if parts else "channel"


def map_post_to_audience(text: str) -> tuple[bool, list[str]]:
    """(direct, Slack ids in order) of a post as map_pr_to_slack_text writes it."""
    return bool(_DIRECT_RE.search(text)), list(dict.fromkeys(_MENTION_RE.findall(text)))


def backfill_audiences(conn: sqlite3.Connection, config: Config, now: int, fetch: Fetch | None = None) -> str:
    """Reads the channel back to the oldest post still missing its audience, once, and fills the audience of each such
    PR from its earliest post. A PR whose audience is on record is left alone, so a second run changes nothing; so is
    one whose reviewers bridge may still ask for, which post_direct would change."""
    oldest = conn.execute(
        """
        SELECT min(coalesce(post_at, reviewed_at)) FROM review_prs
        WHERE closed_at IS NULL AND post_mentions IS NULL AND post_state IN (?, ?, ?)
        """,
        _POSTED_STATES,
    ).fetchone()[0]
    if oldest is None:
        return "nothing to backfill"
    if fetch is None:
        token = read_token(token_path())
        if token is None:
            raise SlackError("no Slack token in ~/.secrets/slack: the backfill reads the channel with it")
        fetch = build_token_fetch(token)
    team_url = str(fetch("auth.test", {}).get("url") or "")
    state = ReadState(TOKEN, f"{int(oldest) // 1000 - 3600}.000000")
    posts: list[SeenPost] = []
    error: str | None = None
    while error is None:
        page, state, error = read_history(fetch, config.review_channel_id, team_url, state, now)
        posts += page
        if state.walk_latest is None:
            break
    if error:
        raise SlackError(f"the channel read stopped: {error}")
    first: dict[tuple[str, int], tuple[tuple[int, int], str]] = {}
    for post in posts:
        if post.ts in config.review_ignored_posts:
            continue
        for repo, number in _PR_URL_RE.findall(post.text):
            key = (repo.lower(), int(number))
            if key not in first or map_ts_to_key(post.ts) < first[key][0]:
                first[key] = (map_ts_to_key(post.ts), post.text)
    filled = 0
    for (repo, number), (_, text) in first.items():
        direct, ids = map_post_to_audience(text)
        filled += conn.execute(
            """
            UPDATE review_prs SET post_direct = ?, post_mentions = ? WHERE lower(repo) = ? AND number = ?
            AND post_mentions IS NULL AND post_state IN (?, ?, ?) AND closed_at IS NULL
            AND (post_seen_at IS NOT NULL OR reviewers_told_at IS NOT NULL)
            """,
            (int(direct), json.dumps(ids), repo, number, *_POSTED_STATES),
        ).rowcount
    left = conn.execute(
        "SELECT count(*) FROM review_prs WHERE closed_at IS NULL AND post_mentions IS NULL AND post_state IN (?, ?, ?)",
        _POSTED_STATES,
    ).fetchone()[0]
    return f"read {len(posts)} posts, filled {filled} PRs, {left} still without an audience"
