import sqlite3
from collections.abc import Generator
from pathlib import Path
from typing import cast

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_asks import LEAD, NAG_CONFIG, Team, write_assistant

from bridge.asks import (
    SUMMARY_MAX_CHARS,
    AskError,
    add_ask,
    get_ask,
    link_card_to_ask,
    list_ask_events,
    map_db_to_asks_page,
    set_ask_summary,
    wait_ask,
)
from bridge.board import Party
from bridge.db import connect
from bridge.feed import add_post

HOUR = 3_600_000
DAY = 24 * HOUR


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection]:
    c = connect(tmp_path / "bridge.db")
    yield c
    c.close()


def queue_pr(conn: sqlite3.Connection, repo: str, number: int, doc_file: str | None) -> None:
    conn.execute(
        "INSERT INTO review_prs (ref, repo, number, title, url, draft, head, head_oid, base, loc, updated_at, "
        "first_seen_at, fetched_at, doc_file) VALUES (?, ?, ?, 't', ?, 0, 'b', 'o', 'main', 1, 0, 0, 0, ?)",
        (f"pr:{repo}#{number}", repo, number, f"https://github.com/{repo}/pull/{number}", doc_file),
    )


def test_a_summary_is_one_short_sentence_and_setting_it_is_not_an_update(conn: sqlite3.Connection) -> None:
    ask = add_ask(
        conn, "alex", "aide", "the export, you know, the weekly one", "tab", [], 0, summary=" Fix the\n export "
    )
    assert ask.summary == "Fix the export"
    with pytest.raises(AskError, match="one plain sentence"):
        add_ask(conn, "alex", "aide", "other words", "tab", [], 0, summary="  ")
    with pytest.raises(AskError, match=f"over {SUMMARY_MAX_CHARS}"):
        set_ask_summary(conn, ask.id, LEAD, "w" * (SUMMARY_MAX_CHARS + 1), HOUR)

    fixed = set_ask_summary(conn, ask.id, LEAD, "Send the weekly export on Fridays", HOUR)
    assert (fixed.summary, fixed.updated_at) == ("Send the weekly export on Fridays", 0)
    assert list_ask_events(conn, ask.id)[-1]["note"] == "summary: Send the weekly export on Fridays"


def test_an_ask_waiting_on_the_owner_names_the_review_or_card_it_waits_for(conn: sqlite3.Connection) -> None:
    def waiting(words: str, why: str, refs: list[str] | None = None, on: str = "owner") -> int:
        ask_id = add_ask(conn, "alex", "aide", words, "tab", refs or [], 0).id
        wait_ask(conn, ask_id, LEAD, on, why, HOUR)
        return ask_id

    def question(title: str, at: int) -> int:
        return add_post(conn, Party("conv-aide", "aide"), "decision", title, "", [], ["A", "B"], at)

    now = 4 * DAY
    queue_pr(conn, "Acme/Web", 12, "web-12.html")
    queue_pr(conn, "Acme/Infra", 3, None)
    reviews = waiting("Delete the old gate", "Theo reviews #12", ["https://github.com/Acme/Web/pull/12"])
    context = waiting("Open the bucket", "Theo grants the bot access", ["https://github.com/Acme/Web/pull/12"])
    question_12 = waiting("Name the job", "Theo answers Q#12", ["https://github.com/Acme/Web/pull/12"])
    other_repo = waiting(
        "Bump the lib", "Theo reviews https://github.com/Other/Lib/pull/12", ["https://github.com/Acme/Web/pull/12"]
    )
    both = waiting("Move the cron", "Theo reviews https://github.com/Acme/Infra/pull/3, then #12")
    tied = waiting("Pick the export format", "Theo picks one")
    card = question("Which format?", now - HOUR)
    link_card_to_ask(conn, tied, card)
    named = waiting("Choose the vendor", f"Theo answers Q#{card}")
    approval = waiting("Merge the vendor switch", f"Theo's approval, after Q#{card}", on="approval")
    hidden = waiting("Pick a colour", "Theo picks one")
    link_card_to_ask(conn, hidden, question("Which colour?", 0))  # older than the Questions column shows
    said = waiting("Rename the bucket", "Theo says which name he wants", ["https://github.com/Acme/Docs/pull/9"])
    other = waiting("Ship the fix", "a colleague's review of #12", on="approval")

    page = map_db_to_asks_page(conn, NAG_CONFIG, now)
    active = cast(list[dict[str, object]], page["active"])
    web = {"text": "your review of Web#12", "url": "/reviews/Acme/Web/12/doc"}
    infra = {"text": "your review of Infra#3", "url": "https://github.com/Acme/Infra/pull/3"}
    answer = {"text": f"your answer to Q#{card}", "url": f"#q-{card}"}
    assert {a["id"]: a["waits_for"] for a in active} == {
        reviews: [web], context: [], question_12: [], other_repo: [], both: [infra, web],
        tied: [answer], named: [answer], approval: [answer], hidden: [], said: [], other: [],
    }  # fmt: skip
    assert [a["id"] for a in active if a["on_you"]] == [
        reviews,
        context,
        question_12,
        other_repo,
        both,
        tied,
        named,
        approval,
        hidden,
        said,
    ]


def test_a_lead_records_an_ask_only_with_a_summary_and_can_fix_it_later(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    write_assistant(bridge_env, "old-b")

    bare = team.guild("ask", "add", "alex", "--words", "Fix the export", pid=team.b)
    assert bare.returncode == 2 and "give --summary" in bare.stderr
    added = team.guild("ask", "add", "alex", "--words", "Fix the export", "--summary", "Fix the export", pid=team.b)
    assert added.returncode == 0, added.stderr
    fixed = team.guild("ask", "note", "1", "--summary", "Make the weekly export finish", pid=team.b)
    assert fixed.returncode == 0 and "summary: Make the weekly export finish" in fixed.stdout
    listed = team.guild("ask", "list", pid=team.b)
    assert "Make the weekly export finish" in listed.stdout and "Fix the export" not in listed.stdout
    with bridge_env.connect() as db:
        assert get_ask(db, 1).summary == "Make the weekly export finish"


def test_an_ask_naming_a_queued_pr_is_told_how_to_say_it_changes_it(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    """A rework ask recorded with the PR only in its words left the PR in the owner's Open block."""
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    write_assistant(bridge_env, "old-b")
    conn = bridge_env.connect()
    with conn:
        queue_pr(conn, "Acme/Web", 12, None)

    def add(*extra: str) -> str:
        done = team.guild("ask", "add", "alex", "--words", "cut #12 down", "--summary", "#12: cut", "--again", *extra,
                          pid=team.b)  # fmt: skip
        assert done.returncode == 0, done.stderr
        return done.stdout

    url = "https://github.com/Acme/Web/pull/12"
    assert f"--ref {url}#rework" in add()
    assert f"--ref {url}#rework" in add("--ref", url)
    assert "#rework" not in add("--ref", f"{url}#rework")
    second = team.guild("ask", "add", "alex", "--words", "other", "--summary", "Other", "--ref", f"{url}#rework",
                        pid=team.b)  # fmt: skip
    assert second.returncode != 0 and "is open with the same words or ref" in second.stderr
