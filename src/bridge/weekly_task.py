import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bridge.asks import AskError, add_ask, send_bodies_from_bridge
from bridge.board import AddressError, MessageStateError, Recipient, resolve_handle
from bridge.config import Config
from bridge.pages import find_local_citations
from bridge.review_post import WORK_HOURS

CATCH_UP_DAYS = 1
"""This many days after the task's weekday it is still sent, once, when that day had none."""


class WeeklyTaskRefused(Exception):
    pass


def send_weekly_task(
    conn: sqlite3.Connection, config: Config, now: int
) -> tuple[str, list[tuple[int, Recipient]]] | None:
    """The week's task to its lead, once per week, from its weekday's morning or the next day's, recorded as an ask
    of that lead; a line saying what was sent and the messages, or None. A text bridge refuses, or an unknown lead,
    raises WeeklyTaskRefused with the reason and nothing is sent; the caller's rollback takes the ask back."""
    if config.weekly_task_day is None or not config.weekly_task_to or not config.weekly_task_file:
        return None
    zone = ZoneInfo(config.work_timezone) if config.work_timezone else None
    local = datetime.fromtimestamp(now / 1000, zone)
    # Not at midnight from bridge serve: from the start of the working day.
    if local.hour < WORK_HOURS[0]:
        return None
    today = local.date()
    due = today - timedelta(days=(today.weekday() - config.weekly_task_day) % 7)
    if (today - due).days > CATCH_UP_DAYS:
        return None
    key = f"weekly-task:{due.isoformat()}"
    if conn.execute("SELECT 1 FROM signal_posts WHERE key = ?", (key,)).fetchone():
        return None
    year, week, _ = due.isocalendar()
    week_id = f"{year}-w{week:02d}"
    text = Path(config.weekly_task_file).expanduser().read_text().replace("{week}", week_id).strip()
    # The week's own page is what the task asks for, so it cannot open yet; any other page it cites must.
    pages_to_make = frozenset(slug for slug in find_local_citations(text) if week_id in slug)
    refused = f"weekly task for {week_id} from {config.weekly_task_file} not sent to {config.weekly_task_to}"
    # An ask, not a bare message: it closes only on another session's verification, or a drop the assistant is told of.
    try:
        owner = resolve_handle(conn, config.weekly_task_to).handle
        ask = add_ask(conn, owner, "bridge", text, f"weekly task {week_id}", [], now)
    except (AddressError, AskError) as exc:
        raise WeeklyTaskRefused(f"{refused}: {exc}") from exc
    text += (
        f"\n\nThis is ask #{ask.id}: `guild ask done {ask.id} --claim '…'` with what you made, and another session "
        f"verifies it; a week with nothing to do is `guild ask drop {ask.id} '…'` with why."
    )
    try:
        bodies = send_bodies_from_bridge(
            conn, config, config.weekly_task_to, text, now, refused_raises=True, pages_to_make=pages_to_make
        )
    except (AddressError, MessageStateError) as exc:
        raise WeeklyTaskRefused(f"{refused}: {exc}") from exc
    sent = [(message_id, recipient) for _, message_id, recipient in bodies]
    if not sent:
        return None
    conn.execute("INSERT INTO signal_posts (key, message_id, posted_at) VALUES (?, ?, ?)", (key, sent[0][0], now))
    return f"weekly task for {week_id} sent to {config.weekly_task_to} as ask #{ask.id}", sent
