"""The review channel's digest of published PRs nobody has settled yet, from bridge's own records."""

import json
import re
import sqlite3
from typing import Any, cast

from bridge.attention import convert_items_to_parent_order
from bridge.config import Config
from bridge.review_post import EXTERNAL, POSTED, POSTED_NO_LINK
from bridge.reviews import PUBLISHED, map_db_to_reviews

TITLE_MAX = 70
NO_ISSUE = "no issue"
_KEY_PREFIX_RE = re.compile(r"^[A-Z]+-\d+:\s*")
_POSTED_STATES = (POSTED, POSTED_NO_LINK, EXTERNAL)


def build_digest(conn: sqlite3.Connection, config: Config, now: int) -> str:
    """Open PRs with a post in the channel that no colleague has approved or asked changes on, by issue, a stack's
    parent first and each child 'on #N'. A stack is read from the whole open queue: a settled PR in its middle
    still links the PRs around it."""
    people = {slack_id: name for name, slack_id in config.review_mention_people}
    queue = sorted(
        cast(list[dict[str, Any]], map_db_to_reviews(conn, config, now)["prs"]), key=lambda pr: pr["first_seen_at"]
    )
    by_ref = {_key(pr["ref"]): pr for pr in queue}
    parents = {_key(pr["ref"]): _key(pr["stack_parent"]) for pr in queue if pr["stack_parent"]}
    groups: dict[str, list[dict[str, Any]]] = {}
    for pr in convert_items_to_parent_order(queue, lambda pr: _key(pr["ref"]), parents):
        if _is_unsettled(conn, pr):
            root = by_ref[_find_root(_key(pr["ref"]), parents, by_ref)]
            groups.setdefault(", ".join(root["issue_keys"]) or NO_ISSUE, []).append(pr)
    lines: list[str] = []
    for key in sorted(groups, key=lambda k: (k == NO_ISSUE, k)):
        lines.append(f"*{key}*")
        lines.extend(_map_pr_to_line(conn, pr, people) for pr in groups[key])
    return "\n".join(lines) if lines else "Nothing waiting."


def _key(ref: object) -> str:
    return str(ref).casefold()


def _find_root(ref: str, parents: dict[str, str], by_ref: dict[str, dict[str, Any]]) -> str:
    """The stack's top; a cycle has none, so its smallest ref stands for every member."""
    path = [ref]
    while (parent := parents.get(path[-1])) in by_ref:
        if parent in path:
            return min(path[path.index(parent) :])
        path.append(parent)
    return path[-1]


def _is_unsettled(conn: sqlite3.Connection, pr: dict[str, Any]) -> bool:
    if pr["draft"] or pr["group"] != PUBLISHED or pr["post_state"] not in _POSTED_STATES:
        return False
    if pr["approved_by"] or pr["bot_approved"]:
        return False
    row = conn.execute("SELECT changes_requested_by FROM review_prs WHERE ref = ?", (pr["ref"],)).fetchone()
    return not json.loads(str(row["changes_requested_by"]))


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
