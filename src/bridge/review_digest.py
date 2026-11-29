"""The review channel's digest of published PRs nobody has settled yet, from bridge's own records."""

import json
import re
import sqlite3
from typing import Any, cast

from bridge.config import Config
from bridge.review_post import EXTERNAL, POSTED, POSTED_NO_LINK
from bridge.reviews import PUBLISHED, map_db_to_reviews

TITLE_MAX = 70
NO_ISSUE = "no issue"
_KEY_PREFIX_RE = re.compile(r"^[A-Z]+-\d+:\s*")
_POSTED_STATES = (POSTED, POSTED_NO_LINK, EXTERNAL)


def build_digest(conn: sqlite3.Connection, config: Config, now: int) -> str:
    """Open PRs with a post in the channel that no colleague has approved or asked changes on, by issue, a stack's
    parent first and each child 'on #N'."""
    people = {slack_id: name for name, slack_id in config.review_mention_people}
    queue = cast(list[dict[str, Any]], map_db_to_reviews(conn, config, now)["prs"])
    waiting = [pr for pr in queue if _is_unsettled(conn, config, pr)]
    by_ref = {str(pr["ref"]).casefold(): pr for pr in waiting}
    groups: dict[str, list[dict[str, Any]]] = {}
    for pr in _order_by_stack(waiting):
        root = pr
        while (parent := by_ref.get(str(root["stack_parent"]).casefold())) is not None:
            root = parent
        groups.setdefault(", ".join(root["issue_keys"]) or NO_ISSUE, []).append(pr)
    lines: list[str] = []
    for key in sorted(groups, key=lambda k: (k == NO_ISSUE, k)):
        lines.append(f"*{key}*")
        lines.extend(_map_pr_to_line(conn, pr, people) for pr in groups[key])
    return "\n".join(lines) if lines else "Nothing waiting."


def _order_by_stack(prs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A parent before its children at any depth; unrelated PRs, and siblings, by when the queue first saw them."""
    refs = {str(pr["ref"]).casefold() for pr in prs}
    children: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for pr in sorted(prs, key=lambda p: p["first_seen_at"]):
        parent = str(pr["stack_parent"]).casefold() if pr["stack_parent"] else None
        if parent in refs:
            children.setdefault(parent, []).append(pr)
        else:
            roots.append(pr)
    ordered: list[dict[str, Any]] = []

    def walk(pr: dict[str, Any]) -> None:
        ordered.append(pr)
        for child in children.get(str(pr["ref"]).casefold(), ()):
            walk(child)

    for root in roots:
        walk(root)
    return ordered


def _is_unsettled(conn: sqlite3.Connection, config: Config, pr: dict[str, Any]) -> bool:
    if pr["draft"] or pr["group"] != PUBLISHED or pr["post_state"] not in _POSTED_STATES:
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
    title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"<{pr['url']}|{pr['label']}> - {title}{stack} - {_map_audience_to_text(row, people)}"


def _map_audience_to_text(row: sqlite3.Row, people: dict[str, str]) -> str:
    if row["post_mentions"] is None:
        return "audience unknown"
    names = [f"@{people.get(i, i)}" for i in json.loads(str(row["post_mentions"]))]
    parts = (["direct"] if row["post_direct"] else []) + names
    return " ".join(parts) if parts else "channel"
