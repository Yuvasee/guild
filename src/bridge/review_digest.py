"""The review channel's digest of published PRs nobody has settled yet, from bridge's own records."""

import json
import re
import sqlite3
from typing import Any, cast

from bridge.attention import convert_items_to_parent_order
from bridge.config import Config
from bridge.review_post import EXTERNAL, POSTED, POSTED_NO_LINK
from bridge.review_queue import (
    PUBLISHED,
    WAITING_LONG_DAYS,
    map_db_to_reviews,
    map_logins_to_rereview_text,
    map_since_to_waiting_days,
)

TITLE_MAX = 70
NO_ISSUE = "no issue"
_KEY_PREFIX_RE = re.compile(r"^[A-Z]+-\d+:\s*")
WAITING_MARK = "⏳"
_POSTED_STATES = (POSTED, POSTED_NO_LINK, EXTERNAL)


def build_digest(conn: sqlite3.Connection, config: Config, now: int) -> str:
    """Open PRs with a post in the channel that no colleague has approved, or, with review_digest_rereview, that wait
    on a colleague to re-review, by issue, a stack's parent first and each child 'on #N'. A stack is read from the
    whole open queue: a settled PR in its middle still links the PRs around it."""
    people = {slack_id: name for name, slack_id in config.review_mention_people}
    queue = sorted(
        cast(list[dict[str, Any]], map_db_to_reviews(conn, config, now)["prs"]), key=lambda pr: pr["first_seen_at"]
    )
    by_ref = {_key(pr["ref"]): pr for pr in queue}
    parents = {_key(pr["ref"]): _key(pr["stack_parent"]) for pr in queue if pr["stack_parent"]}
    groups: dict[str, list[dict[str, Any]]] = {}
    for pr in convert_items_to_parent_order(queue, lambda pr: _key(pr["ref"]), parents):
        if _is_unsettled(pr, config):
            root = by_ref[_find_root(_key(pr["ref"]), parents, by_ref)]
            groups.setdefault(", ".join(root["issue_keys"]) or NO_ISSUE, []).append(pr)
    lines: list[str] = []
    for key in sorted(groups, key=lambda k: (k == NO_ISSUE, k)):
        lines.append(f"*{key}*")
        lines.extend(_map_pr_to_line(conn, config, pr, people, now) for pr in groups[key])
    if not lines:
        return "Nothing waiting."
    if any(line.startswith(WAITING_MARK) for line in lines):
        lines.insert(0, f"{WAITING_MARK} N days = in the channel {WAITING_LONG_DAYS} days or more")
    return "\n".join(lines)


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


def _is_unsettled(pr: dict[str, Any], config: Config) -> bool:
    if pr["draft"] or pr["group"] != PUBLISHED or pr["post_state"] not in _POSTED_STATES:
        return False
    return not (pr["approved_by"] or pr["bot_approved"]) or (config.review_digest_rereview and pr["rereview_since"])


def _map_pr_to_line(
    conn: sqlite3.Connection, config: Config, pr: dict[str, Any], people: dict[str, str], now: int
) -> str:
    row = conn.execute(
        "SELECT post_direct, post_mentions, changes_requested_by FROM review_prs WHERE ref = ?", (pr["ref"],)
    ).fetchone()
    title = _KEY_PREFIX_RE.sub("", " ".join(str(pr["title"]).split()))
    if len(title) > TITLE_MAX:
        title = title[: TITLE_MAX - 1].rstrip() + "…"
    stack = f" (on #{str(pr['stack_parent']).rpartition('#')[2]})" if pr["stack_parent"] else ""
    title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    asked = json.loads(str(row["changes_requested_by"]))
    rereview_since = cast(dict[str, int], pr["rereview_since"]) if config.review_digest_rereview else {}
    asked = [login for login in asked if login not in rereview_since]
    changes = f" - changes requested by {', '.join(asked)}" if asked else ""
    if rereview_since:
        changes += f" - {map_logins_to_rereview_text(f'@{login}' for login in rereview_since)}"
    waiting_days = map_since_to_waiting_days(pr["posted_at"], now) if pr["posted_at"] else None
    waiting = f"{WAITING_MARK} *{waiting_days} days* " if waiting_days else ""
    return f"{waiting}<{pr['url']}|{pr['label']}> - {title}{stack} - {_map_audience_to_text(row, people)}{changes}"


def _map_audience_to_text(row: sqlite3.Row, people: dict[str, str]) -> str:
    if row["post_mentions"] is None:
        return "audience unknown"
    names = [f"@{people.get(i, i)}" for i in json.loads(str(row["post_mentions"]))]
    parts = (["direct"] if row["post_direct"] else []) + names
    return " ".join(parts) if parts else "channel"
