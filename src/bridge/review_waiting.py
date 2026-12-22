"""The one PR the day report names: the longest waiting for the owner's review, or published and still open."""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from bridge.attention import load_projects, map_page_to_ranked_page
from bridge.config import Config
from bridge.review_classify import HIS
from bridge.review_merge import READY, is_approved
from bridge.review_post import EXTERNAL
from bridge.review_queue import (
    DO_NOT_MERGE_RE,
    MS_PER_DAY,
    PUBLISHED,
    WAITING_FOR_YOU,
    WAITING_LONG_DAYS,
    map_db_to_reviews,
)

SHOWN_KEY = "waiting-line:"


@dataclass(frozen=True)
class WaitingPr:
    ref: str
    label: str
    title: str
    url: str
    waits_on: str
    since_ms: int
    age_words: str


def list_long_waiting_prs(conn: sqlite3.Connection, config: Config, now: int) -> list[WaitingPr]:
    """PRs waiting for the owner, or published and open, for more than 7 days, the longest first."""
    page = map_page_to_ranked_page(
        {"needs": []}, map_db_to_reviews(conn, config, now), load_projects(conn), config.project_short_names
    )
    found: list[WaitingPr] = []
    for pr in cast(dict[str, list[dict[str, Any]]], page["reviews"])["prs"]:
        if pr["draft"] or DO_NOT_MERGE_RE.search(str(pr["title"])) or _has_unanswered_comments(pr):
            continue
        row = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (pr["ref"],)).fetchone()
        # An approved PR leaves the published group for the ready one, and is no less unmerged there.
        is_published = pr["group"] in (PUBLISHED, READY) and bool(row["reviewed_at"] or row["post_state"] == EXTERNAL)
        if is_published:
            is_mergeable = is_approved(row) and row["merge_state"] == "CLEAN"
            waits_on = "approved, not merged" if is_mergeable else "published, not merged"
            # The PR's whole age, not its age since publishing: a late re-publish must not hide it.
            since = int(row["first_seen_at"])
            age_words = "days in the queue"
        elif pr["group"] == WAITING_FOR_YOU:
            waits_on = f"waits for {config.owner_name}"
            since = _find_waiting_since(conn, pr)
            age_words = "days"
        else:
            continue
        if now - since > WAITING_LONG_DAYS * MS_PER_DAY:
            found.append(
                WaitingPr(
                    str(pr["ref"]), str(pr["label"]), str(pr["title"]), str(pr["url"]), waits_on, since, age_words
                )
            )
    return sorted(found, key=lambda pr: (pr.since_ms, pr.ref))


def _has_unanswered_comments(pr: dict[str, Any]) -> bool:
    """The owner commented and no commit followed: it waits on the PR's owner, unless only resolving is left."""
    if pr["resolve_threads"] and pr["resolve_is_last"]:
        return False
    return pr["his_last_at"] is not None and not pr["commits_after_his"]


def _find_waiting_since(conn: sqlite3.Connection, pr: dict[str, Any]) -> int:
    """No record says when a PR joined the group: since the queue first saw it, or since the first commit after the
    owner's last comment."""
    fixed_at = conn.execute(
        """
        SELECT min(committed_at) FROM review_heads
        WHERE ref = ?1 AND committed_at > (SELECT max(created_at) FROM review_comments WHERE ref = ?1 AND verdict = ?2)
        """,
        (pr["ref"], HIS),
    ).fetchone()[0]
    return max(int(pr["first_seen_at"]), int(fixed_at or 0))


def record_waiting_line(conn: sqlite3.Connection, config: Config, now: int) -> str | None:
    """The report's line, naming a PR not named in the last 7 days, or named earlier today."""
    zone = ZoneInfo(config.work_timezone) if config.work_timezone else None

    def map_ms_to_date(ms: int) -> date:
        return datetime.fromtimestamp(ms / 1000, zone).date()

    for pr in list_long_waiting_prs(conn, config, now):
        key = f"{SHOWN_KEY}{pr.ref}"
        row = conn.execute("SELECT posted_at FROM signal_posts WHERE key = ?", (key,)).fetchone()
        if row is None or now - row[0] >= WAITING_LONG_DAYS * MS_PER_DAY:
            conn.execute(
                "INSERT OR REPLACE INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)", (key, now)
            )
        elif map_ms_to_date(row[0]) != map_ms_to_date(now):
            continue
        days = (now - pr.since_ms) // MS_PER_DAY
        return f'Longest waiting: {pr.label} "{pr.title}", {pr.waits_on}, {days} {pr.age_words}: {pr.url}'
    return None
