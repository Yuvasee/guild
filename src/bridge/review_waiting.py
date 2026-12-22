"""The one PR the day report names as waiting longest for the owner's review."""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from bridge.attention import load_projects, map_page_to_ranked_page
from bridge.config import Config
from bridge.review_classify import HIS
from bridge.review_queue import COMMENTS_OPEN, MS_PER_DAY, WAITING_FOR_YOU, WAITING_LONG_DAYS, map_db_to_reviews

SHOWN_KEY = "waiting-line:"


@dataclass(frozen=True)
class WaitingPr:
    ref: str
    label: str
    title: str
    url: str
    since_ms: int


def list_long_waiting_prs(conn: sqlite3.Connection, config: Config, now: int) -> list[WaitingPr]:
    """PRs that have waited for the owner for more than 7 days, the longest first."""
    page = map_page_to_ranked_page(
        {"needs": []}, map_db_to_reviews(conn, config, now), load_projects(conn), config.project_short_names
    )
    found = [
        WaitingPr(str(pr["ref"]), str(pr["label"]), str(pr["title"]), str(pr["url"]), _find_waiting_since(conn, pr))
        for pr in cast(dict[str, list[dict[str, Any]]], page["reviews"])["prs"]
        if pr["group"] == WAITING_FOR_YOU
        and (pr["state"] != COMMENTS_OPEN or (pr["resolve_threads"] and pr["resolve_is_last"]))
    ]
    long_waiting = [pr for pr in found if now - pr.since_ms > WAITING_LONG_DAYS * MS_PER_DAY]
    return sorted(long_waiting, key=lambda pr: (pr.since_ms, pr.ref))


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
        return f'Longest waiting for {config.owner_name}: {pr.label} "{pr.title}", {days} days: {pr.url}'
    return None
