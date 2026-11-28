"""Text an agent or bridge typed into a conversation's tab: the transcript records it as typed by a person, so the stats
page leaves out a prompt that matches one of these."""

import hashlib
import re
import sqlite3

from bridge.config import db_path
from bridge.db import HOOK_BUSY_TIMEOUT_MS, HOOK_RETRY_BUSY_TIMEOUT_MS, connect, now_ms, transaction
from bridge.errlog import log_error

_PASTE_TAG_RE = re.compile(r"</?pasted_content[^>]*>")


def map_text_to_hash(text: str) -> str | None:
    """The same for text as typed and as the transcript keeps it: Enter keys, line breaks and Claude Code's paste
    wrapper aside. None for text that is only keys."""
    words = _PASTE_TAG_RE.sub(" ", text).split()
    return hashlib.sha256(" ".join(words).encode()).hexdigest()[:16] if words else None


def find_live_conversation(conn: sqlite3.Connection, session: str | None, pane: str | None) -> str | None:
    """The conversation live in the pane typed into, at this moment: the named pane, or the session's one live
    Claude pane. None when that is not one conversation: the typing then matches nothing."""
    if pane:
        rows = conn.execute(
            "SELECT DISTINCT conversation_id FROM instances WHERE surface = ? AND ended_at IS NULL", (pane,)
        ).fetchall()
    elif session:
        rows = conn.execute(
            "SELECT DISTINCT i.conversation_id FROM instances i JOIN surfaces s ON s.surface = i.surface "
            "WHERE s.agterm_session = ? AND i.ended_at IS NULL",
            (session,),
        ).fetchall()
    else:
        return None
    return str(rows[0][0]) if len(rows) == 1 and rows[0][0] else None


def record_agent_typing(conn: sqlite3.Connection, typed: list[tuple[str | None, str | None, str]], at: int) -> int:
    """Each (agterm session, pane, text) whose text and conversation are known; no write lock for none. The count
    recorded."""
    rows = [
        (conversation_id, text_hash, at)
        for session, pane, text in typed
        if (text_hash := map_text_to_hash(text)) is not None
        and (conversation_id := find_live_conversation(conn, session, pane)) is not None
    ]
    if rows:
        with transaction(conn, retry_busy_timeout_ms=HOOK_RETRY_BUSY_TIMEOUT_MS):
            conn.executemany("INSERT INTO agent_typing (conversation_id, text_hash, typed_at) VALUES (?, ?, ?)", rows)
    return len(rows)


def record_own_typing(session: str, pane: str, text: str) -> None:
    """Bridge typed a prompt into a tab; its mail starts with [bridge], which the stats leave out by itself. A failure
    here never holds a delivery up."""
    if text.lstrip().startswith("[bridge]") or map_text_to_hash(text) is None:
        return
    try:
        conn = connect(db_path(), HOOK_BUSY_TIMEOUT_MS)
        try:
            record_agent_typing(conn, [(session, pane, text)], now_ms())
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        log_error("agent typing", f"not recorded for {session}: {exc}")
