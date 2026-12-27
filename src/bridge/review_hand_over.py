"""PRs of the owner a colleague took over. closed_at is set on their rows too, so the queue's lanes, numbers, notices
and merges, which all read open rows, pass them by; the page lists them on their own."""

import sqlite3

from bridge.board import AddressError, Recipient
from bridge.config import Config
from bridge.review_classify import AGENT_PREFIX
from bridge.review_notices import STALE_DRAFT_READ_WITHIN_MS, record_signal_post, send_to_handle
from bridge.review_queue import MS_PER_DAY, map_ref_to_label

QUIET_AFTER_DAYS = 14
QUIET_KEY = "handed-over-quiet:"


def record_hand_over(conn: sqlite3.Connection, ref: str, to: str, decision: int, by: str, now: int) -> str:
    """Returns the owner's answer, quoted back."""
    item = conn.execute("SELECT kind, answer FROM user_items WHERE id = ?", (decision,)).fetchone()
    if item is None or item["kind"] not in ("decision", "blocked") or not str(item["answer"] or "").strip():
        raise ValueError(f"#{decision} is not a decision or blocked post the owner answered")
    if not to.strip():
        raise ValueError("name who took it over")
    cursor = conn.execute(
        """
        UPDATE review_prs SET handed_over_at = ?1, closed_at = ?1, handed_over_by = ?2, handed_over_to = ?3,
            handed_over_decision = ?4
        WHERE ref = ?5 AND closed_at IS NULL
        """,
        (now, by, " ".join(to.split()), decision, ref),
    )
    if cursor.rowcount == 0:
        raise ValueError(f"{ref} is not an open PR in the queue")
    return str(item["answer"])


def clear_hand_over(conn: sqlite3.Connection, ref: str) -> None:
    cursor = conn.execute(
        """
        UPDATE review_prs SET handed_over_at = NULL, closed_at = NULL, handed_over_by = NULL, handed_over_to = NULL,
            handed_over_decision = NULL
        WHERE ref = ? AND handed_over_at IS NOT NULL
        """,
        (ref,),
    )
    if cursor.rowcount == 0:
        raise ValueError(f"{ref} is not handed over")


def find_last_human_activity(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> int:
    """Its newest commit, review or comment by a person, the hand-over at the earliest. Our agents post under the
    owner's account behind AGENT_PREFIX, so those comments are no person's."""
    bots = [login.casefold() for login in config.review_bot_logins]
    found = conn.execute(
        f"""
        SELECT max(at) FROM (
            SELECT committed_at AS at FROM review_heads WHERE ref = ?1
            UNION ALL
            SELECT created_at FROM review_comments WHERE ref = ?1 AND substr(ltrim(body), 1, ?2) != ?3
              AND lower(coalesce(author, '')) NOT IN ({",".join("?" * len(bots))}))
        """,
        (row["ref"], len(AGENT_PREFIX), AGENT_PREFIX, *bots),
    ).fetchone()[0]
    return max(int(found or 0), int(row["handed_over_at"]))


def list_handed_over_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM review_prs WHERE handed_over_at IS NOT NULL ORDER BY repo, number").fetchall()


def map_db_to_handed_over(conn: sqlite3.Connection, config: Config, now: int) -> list[dict[str, object]]:
    return [
        {
            "label": map_ref_to_label(str(row["ref"])),
            "url": row["url"],
            "title": row["title"],
            "to": row["handed_over_to"],
            "at": row["handed_over_at"],
            "decision": row["handed_over_decision"],
            "days_quiet": max(0, now - find_last_human_activity(conn, config, row)) // MS_PER_DAY,
        }
        for row in list_handed_over_rows(conn)
    ]


def tell_quiet_hand_overs(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """The assistant hears once per quiet stretch and closes the PR by hand."""
    sent: list[tuple[int, Recipient]] = []
    for row in list_handed_over_rows(conn):
        last = find_last_human_activity(conn, config, row)
        key = f"{QUIET_KEY}{row['ref']}|{last}"
        if (
            now - last < QUIET_AFTER_DAYS * MS_PER_DAY
            or now - int(row["fetched_at"]) > STALE_DRAFT_READ_WITHIN_MS
            or row["comments_read_for"] != row["updated_at"]
            or conn.execute("SELECT 1 FROM signal_posts WHERE key = ?", (key,)).fetchone()
        ):
            continue
        text = (
            f"{row['url']} ({row['title']}), handed over to {row['handed_over_to']} (decision "
            f"#{row['handed_over_decision']}): no commit, review or comment by a person for {QUIET_AFTER_DAYS} days. "
            "Close it with a short comment, or take it back: guild review take-back. bridge closes nothing itself."
        )
        try:
            message_id, recipient = send_to_handle(conn, config.assistant_handle, text, now)
        except AddressError as exc:
            print(f"quiet hand-over: nobody to tell about {row['ref']}: {exc}", flush=True)
            continue
        record_signal_post(conn, key, message_id, now)
        sent.append((message_id, recipient))
    return sent
