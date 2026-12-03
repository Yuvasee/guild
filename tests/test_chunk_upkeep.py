import json
import sqlite3
from collections.abc import Generator
from pathlib import Path
from typing import cast

import pytest
from test_capacity import CONFIG, HOUR, WORKDAY_NOON, add_lead

from bridge.capacity import CHUNK_EXPIRE_MS, close_ended_chunks
from bridge.db import connect
from bridge.guildview import add_queue_prs_to_leads
from bridge.leads import list_lead_work, set_lead_work

NOW = WORKDAY_NOON
DAY = 24 * HOUR


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[sqlite3.Connection]:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    c = connect(tmp_path / "bridge.db")
    add_lead(c, "alex", [])
    yield c
    c.close()


def add_state(
    conn: sqlite3.Connection, ref: str, data: dict[str, object], ok_at: int = NOW, error: str | None = None
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO enrichment (ref, data, fetched_at, ok_at, error) VALUES (?, ?, ?, ?, ?)",
        (ref, json.dumps(data), ok_at, ok_at, error),
    )


def close(conn: sqlite3.Connection, at: int = NOW) -> list[tuple[str, str]]:
    return [(chunk.name, chunk.why) for chunk in close_ended_chunks(conn, CONFIG, at)]


def told(conn: sqlite3.Connection) -> list[str]:
    return [str(r[0]) for r in conn.execute("SELECT body FROM messages WHERE from_handle = 'bridge' ORDER BY id")]


def open_names(conn: sqlite3.Connection) -> list[str]:
    return [chunk.name for chunk in list_lead_work(conn, "alex")]


def test_a_chunk_whose_refs_all_ended_is_closed_once_and_its_lead_told_in_one_line(conn: sqlite3.Connection) -> None:
    set_lead_work(conn, "alex", "Export", ["pr:o/r#5", "issue:ABC-1"], NOW - HOUR)
    add_state(conn, "pr:o/r#5", {"state": "MERGED"})
    add_state(conn, "issue:ABC-1", {"state": "Todo", "state_type": "unstarted"})
    assert close(conn) == [], "the issue is open"

    add_state(conn, "issue:ABC-1", {"state": "Done", "state_type": "completed"}, ok_at=NOW - DAY)
    assert close(conn) == [], "a state past its refresh is not trusted"

    add_state(conn, "issue:ABC-1", {"state": "Done", "state_type": "completed"})
    assert close(conn) == [("Export", "all its refs ended; `guild work set` brings it back")]
    assert open_names(conn) == []
    assert told(conn) == ["Closed your chunk 'Export': all its refs ended; `guild work set` brings it back."]
    assert close(conn) == [] and len(told(conn)) == 1, "told once"


def test_a_failed_refresh_keeps_the_chunk(conn: sqlite3.Connection) -> None:
    set_lead_work(conn, "alex", "Reopened", ["pr:o/r#5"], NOW - HOUR)
    add_state(conn, "pr:o/r#5", {"state": "CLOSED"}, ok_at=NOW - 3 * 60_000, error="gh failed: timeout")
    assert close(conn) == [], "the last read failed: the PR may have been reopened"


def test_a_pr_is_found_in_any_case(conn: sqlite3.Connection) -> None:
    set_lead_work(conn, "alex", "Spelled twice", ["issue:ABC-1", "pr:Acme/Web#7", "pr:acme/web#7"], NOW - HOUR)
    add_state(conn, "pr:Acme/Web#7", {"state": "MERGED"})
    add_state(conn, "issue:ABC-1", {"state": "Done", "state_type": "completed"})
    assert [name for name, _ in close(conn)] == ["Spelled twice"], "polling fetches one spelling of a PR"


def test_a_chunk_set_back_after_its_refs_ended_stays_until_it_expires(conn: sqlite3.Connection) -> None:
    set_lead_work(conn, "alex", "Verify after merge", ["pr:o/r#5"], NOW - HOUR)
    add_state(conn, "pr:o/r#5", {"state": "MERGED"})
    assert len(close(conn)) == 1

    set_lead_work(conn, "alex", "Verify after merge", None, NOW)
    add_state(conn, "pr:o/r#5", {"state": "MERGED"}, ok_at=NOW + HOUR)
    assert close(conn, NOW + HOUR) == [], "setting it back says the work goes on"
    set_lead_work(conn, "alex", "Verify after merge", ["pr:o/r#5", "pr:o/r#6"], NOW + HOUR)
    add_state(conn, "pr:o/r#6", {"state": "CLOSED"}, ok_at=NOW + HOUR)
    assert len(close(conn, NOW + HOUR)) == 1, "with a new ref that ended it closes again"

    set_lead_work(conn, "alex", "Verify after merge", None, NOW + 2 * HOUR)
    add_state(conn, "pr:o/r#5", {"state": "MERGED"}, ok_at=NOW + 2 * HOUR + CHUNK_EXPIRE_MS)
    add_state(conn, "pr:o/r#6", {"state": "CLOSED"}, ok_at=NOW + 2 * HOUR + CHUNK_EXPIRE_MS)
    assert close(conn, NOW + 2 * HOUR + CHUNK_EXPIRE_MS) == [
        ("Verify after merge", "untouched 7 days and no open PR; set it again if the work is only waiting")
    ]


def test_chunks_untouched_7_days_expire_only_with_no_open_pr_and_their_lead_hears_in_one_message(
    conn: sqlite3.Connection,
) -> None:
    set_lead_work(conn, "alex", "Plan only", ["issue:ABC-1"], NOW - CHUNK_EXPIRE_MS)
    set_lead_work(conn, "alex", "No refs", None, NOW - CHUNK_EXPIRE_MS)
    set_lead_work(conn, "alex", "Open PR", ["pr:o/r#5"], NOW - CHUNK_EXPIRE_MS)
    set_lead_work(conn, "alex", "PR not read", ["pr:o/r#6"], NOW - CHUNK_EXPIRE_MS)
    set_lead_work(conn, "alex", "Six days", ["issue:ABC-2"], NOW - 6 * DAY)
    add_state(conn, "issue:ABC-1", {"state": "Todo", "state_type": "unstarted"})
    add_state(conn, "pr:o/r#5", {"state": "OPEN"})
    add_state(conn, "pr:o/r#6", {"state": "MERGED"}, ok_at=NOW - DAY)

    expired = "untouched 7 days and no open PR; set it again if the work is only waiting"
    assert sorted(close(conn)) == [("No refs", expired), ("Plan only", expired)]
    assert open_names(conn) == ["Open PR", "PR not read", "Six days"]
    assert len(told(conn)) == 1, "one message to the lead, a line per chunk"
    assert sorted(told(conn)[0].splitlines()) == [
        f"Closed your chunk '{name}': {expired}." for name in ("No refs", "Plan only")
    ]

    set_lead_work(conn, "alex", "Plan only", None, NOW)
    assert "Plan only" in open_names(conn) and close(conn) == [], "set again, it is back for 7 more days"


def test_setting_a_chunk_that_names_an_issue_of_another_open_chunk_merges_them(conn: sqlite3.Connection) -> None:
    set_lead_work(conn, "alex", "Step 1", ["issue:ABC-1", "pr:o/r#1"], NOW - 3 * HOUR, about="first step")
    set_lead_work(conn, "alex", "Other issue", ["issue:ABC-9"], NOW - 2 * HOUR)
    set_lead_work(conn, "alex", "Other issue, again", ["issue:ABC-9"], NOW - HOUR)
    conn.execute("UPDATE lead_work SET done_at = NULL WHERE name = 'Other issue'")

    merged = set_lead_work(conn, "alex", "Step 2", ["issue:abc-1", "pr:o/r#2"], NOW)

    assert merged == ["Step 1"]
    chunks = {chunk.name: chunk for chunk in list_lead_work(conn, "alex")}
    assert sorted(chunks) == ["Other issue", "Other issue, again", "Step 2"], "only the chunks of the one set merge"
    assert chunks["Step 2"].refs == ("issue:abc-1", "pr:o/r#2", "issue:ABC-1", "pr:o/r#1")
    assert chunks["Step 2"].about == "first step", "no about given keeps the merged chunk's"
    assert chunks["Step 2"].set_at == NOW
    assert set_lead_work(conn, "alex", "Step 2", None, NOW + 1) == [], "setting it again merges nothing"


def test_chunks_that_already_share_an_issue_are_merged_into_the_newest_on_the_first_run(
    conn: sqlite3.Connection,
) -> None:
    set_lead_work(conn, "alex", "A", ["issue:ABC-1"], NOW - 3 * DAY, about="old about")
    set_lead_work(conn, "alex", "B", ["issue:ABC-2"], NOW - 2 * DAY)
    set_lead_work(conn, "alex", "C", ["issue:ABC-1", "issue:ABC-2", "pr:o/r#3"], NOW - DAY, about="newest")
    set_lead_work(conn, "alex", "D", ["pr:o/r#3"], NOW - DAY)
    # Written past the merge on set, as chunks set before it was there are.
    conn.execute("UPDATE lead_work SET done_at = NULL")
    conn.execute("UPDATE lead_work SET updated_at = ? WHERE name = 'C'", (NOW - HOUR,))
    add_state(conn, "pr:o/r#3", {"state": "OPEN"})

    closed = close(conn)

    assert sorted(closed) == [
        ("A", "merged into 'C', which names the same issue"),
        ("B", "merged into 'C', which names the same issue"),
    ]
    chunks = {chunk.name: chunk for chunk in list_lead_work(conn, "alex")}
    assert sorted(chunks) == ["C", "D"], "a shared PR alone does not merge"
    assert chunks["C"].refs == ("issue:ABC-1", "issue:ABC-2", "pr:o/r#3")
    assert chunks["C"].about == "newest" and chunks["C"].set_at == NOW - HOUR, "a merge is no set"
    assert told(conn) == [], "a merge is not told"
    assert close(conn) == []


def test_a_queue_pr_no_chunk_names_is_listed_under_its_lead_and_one_with_no_lead_apart(
    conn: sqlite3.Connection,
) -> None:
    set_lead_work(conn, "alex", "Export", ["pr:o/r#1"], NOW)
    add_lead(conn, "old", [])
    set_lead_work(conn, "old", "Left behind", ["pr:o/r#2"], NOW)
    conn.execute("UPDATE leads SET retired_at = ? WHERE name = 'old'", (NOW,))
    guild: dict[str, object] = {"leads": [{"name": "alex", "display_name": "Alex", "work": []}]}

    def pr(number: int, lead: str | None) -> dict[str, object]:
        ref = f"pr:o/r#{number}"
        return {"ref": ref, "label": f"r#{number}", "url": f"u/{number}", "title": f"T{number}", "lead": lead,
                "first_seen_at": NOW - number}  # fmt: skip

    add_queue_prs_to_leads(conn, guild, [pr(1, "Alex"), pr(2, "Alex"), pr(3, None), pr(4, "Gone")])

    lead = cast(list[dict[str, object]], guild["leads"])[0]
    link = {"kind": "pr", "label": "r#2", "url": "u/2", "state": None, "title": "T2", "finished": False}
    assert lead["work"] == [
        {"lead": "alex", "name": "T2", "about": None, "links": [link], "set_at": NOW - 2, "from_queue": True}
    ], "a PR a chunk on the page names is not listed twice; a retired lead's chunk does not hide one"
    assert [p["label"] for p in cast(list[dict[str, object]], guild["queue_prs_without_lead"])] == ["r#3", "r#4"]
