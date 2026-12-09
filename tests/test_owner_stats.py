import io
import json
import os
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from bridge import owner_stats
from bridge.agent_typing import map_text_to_hash
from bridge.board import USER_CONVERSATION
from bridge.cli_guild import cmd_stats_record_tokens, parse_args
from bridge.config import Config, db_path
from bridge.db import connect, transaction
from bridge.gh_quota import CoreQuota
from bridge.owner_stats import (
    OTHER,
    STATS_PAGE_TEXTS_FROM_DAILY_STATS,
    DayTokens,
    OwnerPr,
    PrCache,
    PromptReader,
    count_answers,
    count_answers_opened,
    count_asks,
    count_dashboard_messages,
    count_owner_comments,
    count_prs,
    count_published_prs,
    count_stats,
    count_tab_prompts,
    count_withdrawn_questions,
    find_transcripts,
    list_days,
    list_owner_prompts,
    map_answers_to_median_hours,
    map_conversations_to_agents,
    map_counts_to_values,
    map_daily_stats_to_page,
    map_day_page_to_period_page,
    map_db_to_stats,
    map_json_to_day_tokens,
    map_measures_to_values,
    map_value_to_shown,
    read_pr_cache,
    record_daily_stats,
    record_daily_tokens,
)
from bridge.review_github import GitHubError
from bridge.serve import DashboardState

CONFIG = Config(review_author="me", assistant_handle="aide", work_timezone="UTC")
DAY = 24 * 3_600_000
T0 = 1_795_651_200_000
"""2026-11-26 00:00 UTC."""
HOUR = 3_600_000


def entry(text: object, at: str = "2026-11-26T10:00:00Z", uuid: str = "u1", **extra: Any) -> bytes:
    data = {"type": "user", "uuid": uuid, "timestamp": at, "message": {"role": "user", "content": text}, **extra}
    return json.dumps(data, separators=(",", ":")).encode()


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return connect(tmp_path / "t.db")


def add_tab(c: sqlite3.Connection, name: str, tab: str, parent: str | None = None, tab_name: str | None = None) -> None:
    c.execute(
        "INSERT INTO surfaces (surface, agterm_session, handle, tab_name, updated_at) VALUES (?, ?, ?, ?, 0)",
        (f"s-{name}", tab, name, tab_name),
    )
    c.execute(
        "INSERT INTO instances (instance_id, pid, proc_start_ms, surface, status, first_seen_at, last_observed_at) "
        "VALUES (?, 1, 1, ?, 'idle', 0, 0)",
        (f"i-{name}", f"s-{name}"),
    )
    c.execute(
        "INSERT INTO conversations (conversation_id, instance_id, first_seen_at, last_seen_at) VALUES (?, ?, 0, ?)",
        (f"c-{name}", f"i-{name}", T0),
    )
    if parent:
        c.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES (?, ?)", (tab, parent))


def add_lead(c: sqlite3.Connection, name: str) -> None:
    c.execute(
        "INSERT INTO leads (name, display_name, scope, linear_refs, tint, surface, created_at) "
        "VALUES (?, ?, 's', '[]', 'blue', ?, 0)",
        (name, name.capitalize(), f"s-{name}"),
    )


def test_only_what_the_owner_typed_counts_and_a_paste_is_his_unless_bridge_pasted_mail() -> None:
    lines = [
        entry("ship it", uuid="typed", promptSource="typed"),
        entry("<div>Fix this component</div>", uuid="markup", promptSource="typed"),
        entry('<pasted_content id="1">\nhis long note', uuid="paste"),
        entry("from an older Claude Code with no promptSource", uuid="old"),
        entry("Reply ok", uuid="sdk", promptSource="sdk", entrypoint="sdk-cli"),
        entry("<task-notification> done", uuid="task", promptSource="system"),
        entry("[bridge] Peer messages from other agent sessions", uuid="mail"),
        entry('<pasted_content id="2">\n[bridge] sam on the dashboard (#7): hi', uuid="mail-paste"),
        entry("Your brief is in /tmp/b.md. Read it and do it.", uuid="brief"),
        entry("Guild: you are Bea, a team lead now.", uuid="wake"),
        entry("Another Claude session sent a message: <teammate-message>", uuid="peer"),
        entry("You have bridge messages from bea: run `bridge inbox`.", uuid="old-mail"),
        entry("/compact", uuid="slash"),
        entry("<command-name>/model</command-name>", uuid="command"),
        entry("<local-command-stdout>done</local-command-stdout>", uuid="stdout"),
        entry("<bash-input>ls</bash-input>", uuid="bang"),
        entry("<system-reminder>x</system-reminder>", uuid="reminder"),
        entry("[Request interrupted by user for tool use]", uuid="esc"),
        entry("summary", uuid="compact", isCompactSummary=True),
        entry("meta", uuid="meta", isMeta=True),
        entry("side", uuid="side", isSidechain=True),
        entry([{"type": "tool_result", "content": "out"}], uuid="tool", toolUseResult={"stdout": "out"}),
        json.dumps({"type": "assistant", "uuid": "reply", "message": {"content": "ok"}}).encode(),
        b"not json",
    ]
    assert [uuid for uuid, *_ in list_owner_prompts(lines)] == ["typed", "markup", "paste", "old"]


def test_typed_text_and_its_transcript_prompt_hash_alike() -> None:
    assert map_text_to_hash("Restarted fresh\r") == map_text_to_hash("  Restarted\nfresh ")
    assert map_text_to_hash('<pasted_content id="1">long text</pasted_content>') == map_text_to_hash("long text")
    assert map_text_to_hash("\r") is None
    assert map_text_to_hash("ok") != map_text_to_hash("ok.")


def test_a_transcript_is_read_from_where_the_last_read_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owner_stats, "READ_CHUNK", 7)
    path = tmp_path / "t.jsonl"
    path.write_bytes(entry("one", uuid="a") + b"\n" + entry("two", uuid="b")[:20])
    reader = PromptReader()
    assert [u for u, *_ in reader.read(path)] == ["a"], "a half-written last line waits for the next read"
    path.write_bytes(entry("one", uuid="a") + b"\n" + entry("two", uuid="b") + b"\n")
    assert [u for u, *_ in reader.read(path)] == ["a", "b"]
    path.write_bytes(entry("new", uuid="c") + b"\n")
    assert [u for u, *_ in reader.read(path)] == ["c"], "a shorter file was replaced: read anew"
    missing = reader.read(tmp_path / "gone.jsonl")
    assert missing == []


def test_a_runaway_transcript_line_is_skipped_to_its_end_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owner_stats, "READ_CHUNK", 7)
    monkeypatch.setattr(owner_stats, "MAX_RECORD", 200)
    path = tmp_path / "t.jsonl"
    head = entry("one", uuid="a") + b"\n" + b"x" * 300
    path.write_bytes(head)
    reader = PromptReader()
    assert ([u for u, *_ in reader.read(path)], reader.skipped) == (["a"], 1)
    path.write_bytes(head + b"y" * 300 + b"\n" + entry("two", uuid="b") + b"\n")
    assert ([u for u, *_ in reader.read(path)], reader.skipped) == (["a", "b"], 1), "one line, skipped once"
    whole, parts = tmp_path / "whole.jsonl", tmp_path / "parts.jsonl"
    big = entry("x" * 300, uuid="big")
    whole.write_bytes(big + b"\n")
    parts.write_bytes(big)
    reader = PromptReader()
    reader.read(parts)
    parts.write_bytes(big + b"\n")
    assert (reader.read(whole), reader.read(parts), reader.skipped) == ([], [], 2), "the same either way it was read"


def test_a_conversation_counts_for_its_lead_its_workers_lead_or_the_assistant_and_a_locked_tab_for_nobody(
    conn: sqlite3.Connection,
) -> None:
    with transaction(conn):
        add_tab(conn, "bea", "t-bea")
        add_lead(conn, "bea")
        add_tab(conn, "w1", "t-w1", parent="t-bea")
        add_tab(conn, "aide", "t-aide")
        add_tab(conn, "w2", "t-w2", parent="t-aide")
        add_tab(conn, "probe", "t-probe")
        add_tab(conn, "game", "t-game", tab_name="🔒 game")
        conn.execute(
            "INSERT INTO closed_workers (conversation_id, tab_name, parent_handle, resume_command, closed_at) "
            "VALUES ('c-gone', 'gone', 'bea', 'claude --resume', 0)"
        )
    agents = map_conversations_to_agents(
        conn, CONFIG, ["c-bea", "c-w1", "c-aide", "c-w2", "c-probe", "c-game", "c-gone"]
    )
    assert agents == {
        "c-bea": "bea",
        "c-w1": "bea",
        "c-aide": "aide",
        "c-w2": "aide",
        "c-probe": OTHER,
        "c-gone": "bea",
    }


def test_tab_prompts_count_once_per_entry_though_a_resumed_transcript_repeats_them(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    first.write_bytes(entry("hi", uuid="x") + b"\n")
    second.write_bytes(entry("hi", uuid="x") + b"\n" + entry("more", "2026-11-27T09:00:00Z", uuid="y") + b"\n")
    reader = PromptReader()
    found = count_tab_prompts(
        {"c1": first, "c2": second, "c3": first},
        {"c1": "bea", "c2": "bea"},
        reader.read,
        owner_stats.AgentTyping(conn, T0),
        T0,
        None,
    )
    assert found == {"bea": {"2026-11-26": 1, "2026-11-27": 1}}


def add_typing(c: sqlite3.Connection, conversation_id: str, text: str, at: int) -> None:
    c.execute(
        "INSERT INTO agent_typing (conversation_id, text_hash, typed_at) VALUES (?, ?, ?)",
        (conversation_id, map_text_to_hash(text), at),
    )


def test_a_prompt_an_agent_typed_into_that_conversation_soon_after_is_left_out_once(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    with transaction(conn):
        add_typing(conn, "c-bea", "Restarted fresh.\r", T0 + 10 * HOUR - 30_000)
        add_typing(conn, "c-bea", "later", T0 + 11 * HOUR)
    bea, sam = tmp_path / "bea.jsonl", tmp_path / "sam.jsonl"
    bea.write_bytes(
        b"\n".join(
            [
                entry("Restarted fresh.", uuid="b1"),
                entry("Restarted fresh.", "2026-11-26T10:01:00Z", uuid="b2"),
                entry("Restarted fresh.", "2026-11-26T12:00:00Z", uuid="b3"),
                entry("later", "2026-11-26T10:30:00Z", uuid="b4"),
                b"",
            ]
        )
    )
    sam.write_bytes(entry("Restarted fresh.", uuid="s1") + b"\n")
    typing = owner_stats.AgentTyping(conn, T0)
    found = count_tab_prompts(
        {"c-bea": bea, "c-sam": sam}, {"c-bea": "bea", "c-sam": "sam"}, PromptReader().read, typing, T0, None
    )
    assert found == {"bea": {"2026-11-26": 3}, "sam": {"2026-11-26": 1}}, (
        "one record leaves out one prompt of its conversation; another conversation, a prompt before the typing and "
        "one two hours on count"
    )
    assert (typing.left_out, typing.first_at) == (1, T0 + 10 * HOUR - 30_000)


def test_a_resumed_conversation_keeps_its_left_out_prompts_whatever_order_the_transcripts_are_read(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    with transaction(conn):
        add_typing(conn, "c-old", "continue", T0 + 10 * HOUR)
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old.write_bytes(entry("continue", uuid="r1") + b"\n")
    new.write_bytes(entry("continue", uuid="r1") + b"\n" + entry("continue", "2026-11-26T10:05:00Z", uuid="r2") + b"\n")
    agents = {"c-old": "bea", "c-new": "bea"}
    for transcripts in ({"c-new": new, "c-old": old}, {"c-old": old, "c-new": new}):
        found = count_tab_prompts(transcripts, agents, PromptReader().read, owner_stats.AgentTyping(conn, T0), T0, None)
        assert found == {"bea": {"2026-11-26": 1}}


def test_dashboard_messages_count_once_per_agent_and_once_in_all_and_never_for_a_locked_tab(
    conn: sqlite3.Connection,
) -> None:
    with transaction(conn):
        add_lead(conn, "bea")
        add_tab(conn, "game", "t-game", tab_name="🔒 game")
        for message_id in (1, 2, 3):
            conn.execute(
                "INSERT INTO messages (id, created_at, from_conversation, from_handle, kind, body) "
                "VALUES (?, ?, ?, 'sam', 'info', 'x')",
                (message_id, T0 + HOUR, USER_CONVERSATION),
            )
        recipients = [
            (1, "c-bea", "bea"),
            (1, "c-w", "w"),
            (1, "c-x", "x"),
            (2, "c-aide", "aide"),
            (2, "c-game", "game"),
            (3, "c-bea", "bea"),
        ]
        conn.executemany(
            "INSERT INTO message_recipients (message_id, conversation_id, handle) VALUES (?, ?, ?)", recipients
        )
        conn.execute(
            "INSERT INTO user_items (created_at, severity, text, source, answer_message_id) "
            "VALUES (0, 'action', 'q', 'agent', 3)"
        )
    per_agent, total = count_dashboard_messages(conn, CONFIG, {"c-w": "bea"}, T0, None)
    assert per_agent == {"bea": {"2026-11-26": 1}, OTHER: {"2026-11-26": 1}, "aide": {"2026-11-26": 1}}
    assert total == {"2026-11-26": 2}, "a message to three agents is one message; an answer to a post is none"


def add_item(c: sqlite3.Connection, kind: str = "decision", created: int = T0, **fields: object) -> None:
    columns = ["kind", "created_at", "severity", "text", "source", *fields]
    c.execute(
        f"INSERT INTO user_items ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        (kind, created, "action", "q", "agent", *fields.values()),
    )


def test_answers_split_by_button_recommended_typed_and_chat(conn: sqlite3.Connection) -> None:
    options = json.dumps(["Ship", "Wait"])
    body = "What: release.\nMy pick: Ship. It is ready."
    with transaction(conn):
        add_item(conn, answer="Ship", answered_at=T0 + HOUR, options=options, body=body)
        add_item(conn, answer="Wait", answered_at=T0 + HOUR, options=options, body=body)
        add_item(conn, kind="blocked", answer="do it Monday", answered_at=T0 + HOUR, options=options, body=body)
        add_item(conn, answer="Ship", answered_at=T0 + HOUR, answered_by="aide", options=options, body=body)
        add_item(conn, kind="done", answer="Ship", answered_at=T0 + HOUR, options=options)
    found = count_answers(conn, CONFIG, T0, None)
    assert found == {
        "button": {"2026-11-26": 2},
        "pick": {"2026-11-26": 1},
        "typed": {"2026-11-26": 1},
        "chat": {"2026-11-26": 1},
    }


def test_the_median_wait_is_over_the_questions_answered_that_day(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for hours in (1, 2, 10):
            add_item(conn, created=T0, answer="x", answered_at=T0 + hours * HOUR)
        add_item(conn, created=T0 + 2 * DAY, answer="x", answered_at=T0 + 2 * DAY + 60_000)
    medians = map_answers_to_median_hours(conn, CONFIG, T0, None)
    assert medians == {"2026-11-26": 2.0, "2026-11-28": 0.0}
    days = ["2026-11-26", "2026-11-27", "2026-11-28"]
    assert map_measures_to_values(medians, days) == [2.0, None, 0.0], "a day with no answer is blank, a 0 stays 0"


def test_withdrawn_questions_are_closed_with_no_answer(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_item(conn, resolved_at=T0 + HOUR)
        add_item(conn, resolved_at=T0 + HOUR, answer="x", answered_at=T0)
        add_item(conn, kind="done", resolved_at=T0 + HOUR)
    assert count_withdrawn_questions(conn, CONFIG, T0, None) == {"2026-11-26": 1}


def test_answers_opened_count_done_and_insight_posts_by_when_he_opened_them(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_item(conn, kind="done", opened_at=T0 + HOUR)
        add_item(conn, kind="insight", opened_at=T0 + DAY)
        add_item(conn, kind="decision", opened_at=T0 + HOUR)
        add_item(conn, kind="done")
    assert count_answers_opened(conn, CONFIG, T0, None) == {"2026-11-26": 1, "2026-11-27": 1}


def test_the_feed_lines_leave_out_posts_from_a_locked_tab(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_tab(conn, "aide", "t-aide")
        add_tab(conn, "game", "t-game", tab_name="🔒 game")
        for conversation_id in ("c-aide", "c-game", None):
            add_item(conn, answer="mine", answered_at=T0 + HOUR, from_conversation=conversation_id)
            add_item(conn, resolved_at=T0 + HOUR, from_conversation=conversation_id)
            add_item(conn, kind="done", opened_at=T0 + HOUR, from_conversation=conversation_id)
    assert count_answers(conn, CONFIG, T0, None)["typed"] == {"2026-11-26": 2}
    assert map_answers_to_median_hours(conn, CONFIG, T0, None) == {"2026-11-26": 1.0}
    assert count_withdrawn_questions(conn, CONFIG, T0, None) == {"2026-11-26": 2}
    assert count_answers_opened(conn, CONFIG, T0, None) == {"2026-11-26": 2}


def test_published_prs_count_by_their_post_time_and_leave_out_the_ignored_posts(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        posts = [
            (1, f"{T0 // 1000 - 86400}.000100"),
            (2, f"{T0 // 1000 + 60}.000200"),
            (3, f"{T0 // 1000 + 90}.3"),
            (4, f"{T0 // 1000 + 99}.4"),
        ]
        for number, ts in posts:
            conn.execute(
                "INSERT INTO review_slack_posts (repo, number, ts, seen_at) VALUES ('o/r', ?, ?, ?)", (number, ts, T0)
            )
    config = Config(review_ignored_posts=(f"{T0 // 1000 + 90}.3",), work_timezone="UTC")
    found = count_published_prs(conn, config, ["O/r#1", "O/r#2", "O/r#3"], T0 - DAY, None)
    assert found == {"2026-11-25": 1, "2026-11-26": 1}, "his PRs by when posted; #4 is a colleague's"


def test_his_comments_are_the_ones_the_review_queue_judged_his(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for comment_id, verdict in (("a", "his"), ("b", "agent"), ("c", "unclear")):
            conn.execute(
                "INSERT INTO review_comments (ref, comment_id, created_at, body, url, verdict) "
                "VALUES ('pr:o/r#1', ?, ?, 'x', 'u', ?)",
                (comment_id, T0, verdict),
            )
    assert count_owner_comments(conn, T0, None) == {"2026-11-26": 1}


def test_asks_count_recorded_resolved_verified_and_reopened(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO asks (id, owner, recorded_by, words, source, state, created_at, updated_at) "
            "VALUES (1, 'bea', 'aide', 'w', 's', 'open', ?, ?)",
            (T0, T0),
        )
        events = [
            (T0 + DAY, "verified", "ok"),
            (T0 + DAY + 1, "closed", "auto"),
            (T0 + DAY + 2, "open", "reopened: still broken"),
            (T0 + DAY + 3, None, "a note"),
            (T0 + DAY + 4, "done_claimed", "x"),
            (T0 + 2 * DAY, "closed", "owner"),
        ]
        for at, state, note in events:
            conn.execute(
                "INSERT INTO ask_events (ask_id, at, by, state, note) VALUES (1, ?, 'v', ?, ?)", (at, state, note)
            )
    found = count_asks(conn, T0, None)
    assert found == {
        "recorded": {"2026-11-26": 1},
        "resolved": {"2026-11-27": 1, "2026-11-28": 1},
        "verified": {"2026-11-27": 1},
        "reopened": {"2026-11-27": 1},
    }, "closing a verified ask is not a second resolution; resolving it again after a reopen is"


def test_prs_count_by_the_day_each_thing_happened() -> None:
    prs = [
        OwnerPr(T0 + HOUR, T0 + DAY, T0 + DAY, 100),
        OwnerPr(T0 + HOUR, None, T0 + DAY, 30),
        OwnerPr(T0 - DAY, T0 + HOUR, T0 + HOUR, 7),
        OwnerPr(T0 + DAY, None, None, 5),
    ]
    found = count_prs(prs, T0, None)
    assert found == {
        "opened": {"2026-11-26": 2, "2026-11-27": 1},
        "merged": {"2026-11-27": 1, "2026-11-26": 1},
        "closed": {"2026-11-27": 1},
        "loc_written": {"2026-11-26": 130, "2026-11-27": 5},
        "loc_merged": {"2026-11-27": 100, "2026-11-26": 7},
    }


def pr_node(number: int, merged: str | None = None, files: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "number": number,
        "repository": {"nameWithOwner": "o/r"},
        "createdAt": "2026-11-26T10:00:00Z",
        "mergedAt": merged,
        "closedAt": merged,
        "additions": 120,
        "deletions": 30,
        "files": {"pageInfo": {"hasNextPage": False}, "nodes": files or []},
    }


class FakeGitHub:
    """GraphQL searches answer from `answer(query, page)`; REST file lists from `files`."""

    def __init__(self, answer: Callable[[str, int], dict[str, object]], files: list[Any] | None = None) -> None:
        self.answer = answer
        self.files = files or []
        self.queries: list[str] = []
        self.rest: list[str] = []

    def __call__(self, args: list[str], timeout_s: float = 0) -> str:
        if args[:2] == ["api", "graphql"]:
            query = next(a for a in args if a.startswith("q="))[2:]
            page = sum(1 for q in self.queries if q == query)
            self.queries.append(query)
            return json.dumps({"data": {"search": self.answer(query, page)}})
        self.rest.append(args[-1])
        return json.dumps([self.files])


def one_page(*nodes: dict[str, object], count: int | None = None) -> dict[str, object]:
    return {
        "issueCount": len(nodes) if count is None else count,
        "pageInfo": {"hasNextPage": False},
        "nodes": list(nodes),
    }


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(fake: FakeGitHub) -> FakeGitHub:
        monkeypatch.setattr(owner_stats.review_github, "run_gh", fake)
        return fake

    return install


def test_owner_prs_are_paged_and_lose_lockfiles_past_their_first_hundred_files(github: Any) -> None:
    big = pr_node(2, "2026-11-27T10:00:00Z", [{"path": "a.py", "additions": 1, "deletions": 0}])
    big["files"] = {"pageInfo": {"hasNextPage": True}, "nodes": [{"path": "a.py", "additions": 1, "deletions": 0}]}

    def answer(_: str, page: int) -> dict[str, object]:
        if page == 0:
            return {"issueCount": 2, "pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [pr_node(1)]}
        return one_page(big, count=2)

    fake = github(FakeGitHub(answer, files=[{"filename": "a/uv.lock", "additions": 100, "deletions": 0}]))
    prs, capped = owner_stats.search_owner_prs(CONFIG, "created:x", lambda: None)
    assert {k: v.loc for k, v in prs.items()} == {"o/r#1": 150, "o/r#2": 50}
    assert (capped, fake.rest) == (False, ["repos/o/r/pulls/2/files?per_page=100"])


def test_the_first_read_goes_a_window_at_a_time_from_the_utc_start_and_takes_older_prs_updated_since(
    github: Any,
) -> None:
    fake = github(FakeGitHub(lambda q, _: one_page(pr_node(len(q)))))
    since = 1_792_270_800_000
    """2026-10-17 21:00 UTC: midnight in a zone 3 hours east."""
    owner_stats.fetch_owner_prs(CONFIG, since, since + 40 * DAY, lambda: None)
    assert fake.queries == [
        "is:pr author:me created:2026-10-17T21:00:00Z..2026-11-16T20:59:59Z",
        "is:pr author:me created:2026-11-16T21:00:00Z..2026-11-26T21:59:59Z",
        "is:pr author:me created:<2026-10-17T21:00:00Z updated:>=2026-10-17T21:00:00Z",
    ]


def test_a_read_from_now_has_no_created_window_and_does_not_fail(github: Any) -> None:
    fake = github(FakeGitHub(lambda q, _: one_page()))
    assert owner_stats.fetch_owner_prs(CONFIG, T0, T0, lambda: None) == ({}, [])
    assert fake.queries == ["is:pr author:me created:<2026-11-26T00:00:00Z updated:>=2026-11-26T00:00:00Z"]


def store(tmp_path: Path, refusal: str | None = None, core: str | None = None) -> owner_stats.PrStore:
    return owner_stats.PrStore(tmp_path / "prs.json", lambda _: refusal, lambda _: core)


def test_the_store_reads_github_at_most_hourly_and_then_only_what_changed(tmp_path: Path, github: Any) -> None:
    fake = github(FakeGitHub(lambda q, _: one_page(pr_node(len(fake.queries)))))
    prs = store(tmp_path)
    prs.refresh(CONFIG, T0 - DAY, T0)
    first = prs.view(CONFIG, T0 - DAY, T0 + HOUR - 1)
    reads = len(fake.queries)
    prs.refresh(CONFIG, T0 - DAY, T0 + HOUR)
    assert first.fetched_at == T0 and not first.loading and reads == 2, "one window and the older-updated search"
    assert fake.queries[-1] == "is:pr author:me updated:>=2026-11-25T00:00:00Z"
    again = store(tmp_path).view(CONFIG, T0 - DAY, T0 + HOUR + 1)
    assert (again.fetched_at, len(again.prs), len(fake.queries)) == (T0 + HOUR, 3, reads + 1), "from the file"


def test_a_capped_search_says_the_history_is_incomplete_and_the_next_read_is_full_again(
    tmp_path: Path, github: Any
) -> None:
    fake = github(FakeGitHub(lambda q, _: one_page(pr_node(1), count=1001 if "created:2026" in q else 1)))
    prs = store(tmp_path)
    prs.refresh(CONFIG, T0 - DAY, T0)
    view = prs.view(CONFIG, T0 - DAY, T0)
    assert view.incomplete and "created:2026-11-25" in view.incomplete
    prs.refresh(CONFIG, T0 - DAY, T0 + HOUR)
    assert fake.queries[-1].startswith("is:pr author:me created:<"), "not marked full: it reads everything again"


def test_a_capped_recent_read_keeps_the_warning_until_a_full_read_is_not_capped(tmp_path: Path, github: Any) -> None:
    cap = {"recent": False}

    def answer(q: str, _: int) -> dict[str, object]:
        recent = q.startswith("is:pr author:me updated:")
        return one_page(pr_node(1), count=1001 if recent and cap["recent"] else 1)

    fake = github(FakeGitHub(answer))
    prs = store(tmp_path)
    prs.refresh(CONFIG, T0 - DAY, T0)
    cap["recent"] = True
    prs.refresh(CONFIG, T0 - DAY, T0 + HOUR)
    view = prs.view(CONFIG, T0 - DAY, T0 + HOUR)
    assert (view.incomplete, view.since_ms) == ("GitHub's 1000-result cap cut recent updates", None)
    reads = len(fake.queries)
    prs.refresh(CONFIG, T0 - DAY, T0 + 2 * HOUR)
    view = prs.view(CONFIG, T0 - DAY, T0 + 2 * HOUR)
    assert any("created:" in q for q in fake.queries[reads:]), "the read after a cut one is full"
    assert (view.incomplete, view.since_ms) == (None, T0 - DAY)


def test_a_low_rest_quota_stops_the_file_pages_and_says_why(tmp_path: Path, github: Any) -> None:
    big = pr_node(2)
    big["files"] = {"pageInfo": {"hasNextPage": True}, "nodes": []}
    fake = github(FakeGitHub(lambda q, _: one_page(big)))
    prs = store(tmp_path, core="REST quota low")
    prs.refresh(CONFIG, T0 - DAY, T0)
    view = prs.view(CONFIG, T0 - DAY, T0)
    assert (view.error, view.fetched_at, fake.rest) == ("REST quota low", None, [])


def test_a_bug_in_the_read_shows_in_the_header_is_logged_and_does_not_hold_the_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    logged: list[str] = []

    def fetch(config: Config, since: int, now: int, core_refusal: Callable[[], str | None]) -> Any:
        calls.append(now)
        raise ValueError("bad window")

    monkeypatch.setattr(owner_stats, "fetch_owner_prs", fetch)

    def log(context: str, detail: str) -> None:
        logged.append(detail)

    monkeypatch.setattr(owner_stats, "log_error", log)
    prs = store(tmp_path)
    prs.refresh_or_log(CONFIG, T0 - DAY, T0)
    view = prs.view(CONFIG, T0 - DAY, T0 + 1)
    assert view.error == "read failed: ValueError: bad window"
    assert calls == [T0, T0 + 1], "the next page load read again"
    assert logged and "ValueError" in logged[0]


def test_a_cache_that_cannot_be_written_still_holds_the_hour_and_says_so(tmp_path: Path, github: Any) -> None:
    fake = github(FakeGitHub(lambda q, _: one_page(pr_node(1))))
    (tmp_path / "file").write_text("")
    prs = owner_stats.PrStore(tmp_path / "file" / "prs.json", lambda _: None, lambda _: None)
    prs.refresh(CONFIG, T0 - DAY, T0)
    reads = len(fake.queries)
    view = prs.view(CONFIG, T0 - DAY, T0 + 1)
    assert view.write_error and view.write_error.startswith("cache not saved")
    assert (len(fake.queries), view.fetched_at, view.loading) == (reads, T0, False)


def test_another_account_or_loc_rules_read_everything_anew(tmp_path: Path, github: Any) -> None:
    github(FakeGitHub(lambda q, _: one_page(pr_node(2 if "author:you" in q else 1))))
    prs = store(tmp_path)
    prs.refresh(CONFIG, T0 - DAY, T0)
    other = Config(review_author="you", work_timezone="UTC")
    assert set(prs.view(other, T0 - DAY, T0 + 1).prs) == {"o/r#2"}, "a full read for the other account, not a merge"
    rules = Config(review_author="me", review_generated_files=("gen.ts",), work_timezone="UTC")
    assert read_pr_cache(tmp_path / "prs.json").identity != owner_stats.map_config_to_identity(rules)


@pytest.mark.parametrize(
    "text",
    [
        '{"prs": []}',
        '{"prs": {}, "tried_at": "soon"}',
        "not json",
        '{"prs": {"a": [1]}}',
        '{"prs": {"a": [1, null, null, 1e400]}}',
        '{"prs": {"a": [1e400, null, null, 1]}}',
        '{"prs": {"a": [null, null, null, 1]}}',
        '{"prs": {}, "fetched_at": 1e400}',
    ],
)
def test_a_cache_file_of_the_wrong_shape_reads_as_none(tmp_path: Path, text: str) -> None:
    path = tmp_path / "prs.json"
    path.write_text(text)
    assert read_pr_cache(path) == owner_stats.PrCache()


def test_a_low_graphql_quota_or_a_failed_read_keeps_the_cached_prs_and_says_why(tmp_path: Path, github: Any) -> None:
    github(FakeGitHub(lambda q, _: one_page(pr_node(1))))
    store(tmp_path).refresh(CONFIG, T0 - DAY, T0)
    low = store(tmp_path, "GraphQL quota low")
    low.refresh(CONFIG, T0 - DAY, T0 + HOUR)
    assert (set(low.view(CONFIG, T0 - DAY, T0 + HOUR).prs), low.view(CONFIG, T0 - DAY, T0 + HOUR).error) == (
        {"o/r#1"},
        "GraphQL quota low",
    )

    def broken(q: str, _: int) -> dict[str, object]:
        raise GitHubError("gh failed: boom")

    github(FakeGitHub(broken))
    failing = store(tmp_path)
    failing.refresh(CONFIG, T0 - DAY, T0 + 2 * HOUR)
    view = failing.view(CONFIG, T0 - DAY, T0 + 2 * HOUR)
    assert (set(view.prs), view.error, view.fetched_at) == ({"o/r#1"}, "gh failed: boom", T0)
    assert store(tmp_path).view(Config(), T0, T0).error == "review_author is not set"


def test_the_quota_check_reads_the_graphql_bucket() -> None:
    low = CoreQuota(remaining=100, limit=5000, reset_at=1_795_651_200)
    assert (
        owner_stats.find_graphql_refusal(1500, lambda: low) == "GraphQL quota 100/5000 < 1500 reserve, resets 00:00 UTC"
    )
    assert owner_stats.find_graphql_refusal(50, lambda: low) is None
    assert owner_stats.find_graphql_refusal(1500, lambda: None) is None


def test_a_page_with_no_cached_prs_waits_briefly_then_shows_github_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    monkeypatch.setattr(owner_stats, "FIRST_WAIT_S", 0.05)

    def refresh(self: owner_stats.PrStore, config: Config, since: int, now: int) -> None:
        release.wait(5)

    monkeypatch.setattr(owner_stats.PrStore, "refresh", refresh)
    prs = store(tmp_path)
    view = prs.view(CONFIG, T0 - DAY, T0)
    release.set()
    assert view.loading and view.fetched_at is None


def test_a_line_is_blank_before_its_source_has_a_record() -> None:
    days = ["2026-11-25", "2026-11-26", "2026-11-27"]
    assert map_counts_to_values({"2026-11-26": 1500}, days) == [None, 1500, 0]
    assert [map_value_to_shown(v, "kloc") for v in (None, 1500, 0)] == [None, 1.5, 0]
    assert map_counts_to_values({}, days) == [None, None, None]


def test_the_page_data_has_every_line_over_every_day(conn: sqlite3.Connection, tmp_path: Path) -> None:
    with transaction(conn):
        add_tab(conn, "aide", "t-aide")
        conn.execute(
            "INSERT INTO messages (id, created_at, from_conversation, from_handle, kind, body) "
            "VALUES (1, ?, ?, 'sam', 'info', 'x')",
            (T0 + HOUR, USER_CONVERSATION),
        )
        conn.execute(
            "INSERT INTO message_recipients (message_id, conversation_id, handle) VALUES (1, 'c-aide', 'aide')"
        )
        transcript = tmp_path / "c.jsonl"
        transcript.write_bytes(entry("hi", "2026-11-27T08:00:00Z") + b"\n")
        conn.execute(
            "UPDATE conversations SET transcript_path = ? WHERE conversation_id = 'c-aide'", (str(transcript),)
        )
    stats = map_db_to_stats(
        conn, CONFIG, T0 + DAY + 9 * HOUR, PromptReader().read, lambda _: read_pr_cache(tmp_path / "none")
    )
    assert stats["github"] == {
        "fetched_at": None,
        "error": None,
        "incomplete": None,
        "write_error": None,
        "loading": False,
        "prs": 0,
    }
    lines: Any = stats["lines"]
    by_key = {line["key"]: line for line in lines}
    assert stats["days"] == ["2026-11-26", "2026-11-27"]
    assert by_key["msg_aide"]["values"] == [1, 1]
    assert by_key["msg_all"]["values"] == [1, 1]
    assert by_key["loc_merged"]["unit"] == "kloc"
    assert by_key["q_hours"]["unit"] == "hours"
    assert [line["key"] for line in lines if line["main"]] == [
        "msg_all", "q_answered", "asks_recorded", "pr_merged", "loc_merged", "comments",
    ]  # fmt: skip
    assert stats["agent_typed"] == {"since": None, "left_out": 0}
    assert {line["group"] for line in lines} == {"Messages", "Questions", "Asks", "PRs", "Lines of code", "Comments"}


def test_messages_are_blank_on_days_whose_transcripts_claude_code_has_deleted(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owner_stats, "TRANSCRIPT_KEEP_DAYS", 1)
    with transaction(conn):
        conn.execute(
            "INSERT INTO messages (id, created_at, from_conversation, from_handle, kind, body) "
            "VALUES (1, ?, ?, 'sam', 'info', 'x')",
            (T0 + HOUR, USER_CONVERSATION),
        )
        add_tab(conn, "aide", "t-aide")
        conn.execute(
            "INSERT INTO message_recipients (message_id, conversation_id, handle) VALUES (1, 'c-aide', 'aide')"
        )
        add_item(conn, answer="mine", answered_at=T0 + HOUR)
    stats = map_db_to_stats(
        conn, CONFIG, T0 + 2 * DAY + HOUR, PromptReader().read, lambda _: read_pr_cache(tmp_path / "none")
    )
    lines: Any = stats["lines"]
    by_key = {line["key"]: line for line in lines}
    assert by_key["msg_all"]["values"] == [None, 0, 0]
    assert by_key["q_typed"]["values"] == [1, 0, 0], "other sources keep their history"


def add_message(c: sqlite3.Connection, message_id: int, at: int) -> None:
    c.execute(
        "INSERT INTO messages (id, created_at, from_conversation, from_handle, kind, body) "
        "VALUES (?, ?, ?, 'sam', 'info', 'x')",
        (message_id, at, USER_CONVERSATION),
    )
    c.execute(
        "INSERT INTO message_recipients (message_id, conversation_id, handle) VALUES (?, 'c-aide', 'aide')",
        (message_id,),
    )


def recorded(c: sqlite3.Connection, key: str) -> dict[str, tuple[float, int]]:
    rows = c.execute("SELECT day, value, frozen FROM daily_stats WHERE line_key = ?", (key,))
    return {str(day): (float(value), int(frozen)) for day, value, frozen in rows}


def record(c: sqlite3.Connection, now: int, prs: PrCache | None = None, oldest_transcript_at: int | None = 0) -> None:
    stats = count_stats(c, CONFIG, now, PromptReader().read, lambda _: prs or PrCache())
    with transaction(c):
        record_daily_stats(c, CONFIG, stats, now, oldest_transcript_at)


def test_a_messages_day_freezes_an_hour_after_it_ends_and_is_never_written_again(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_tab(conn, "aide", "t-aide")
        add_message(conn, 1, T0 + HOUR)
    record(conn, T0 + DAY + HOUR // 2)
    assert recorded(conn, "msg_all") == {"2026-11-26": (1, 0), "2026-11-27": (0, 0)}, "the day ended under an hour ago"
    record(conn, T0 + DAY + 2 * HOUR)
    assert recorded(conn, "msg_all") == {"2026-11-26": (1, 1), "2026-11-27": (0, 0)}
    with transaction(conn):
        add_message(conn, 2, T0 + 2 * HOUR)
        add_message(conn, 3, T0 + DAY + HOUR)
    record(conn, T0 + DAY + 3 * HOUR)
    assert recorded(conn, "msg_all") == {"2026-11-26": (1, 1), "2026-11-27": (1, 0)}, "only today is written again"


def test_messages_cover_days_after_the_oldest_transcript_and_always_yesterday_and_today(
    conn: sqlite3.Connection,
) -> None:
    with transaction(conn):
        add_tab(conn, "aide", "t-aide")
        for n in range(4):
            add_message(conn, n + 1, T0 + n * DAY + HOUR)
            add_item(conn, answer="mine", answered_at=T0 + n * DAY + HOUR)
    now = T0 + 3 * DAY + 5 * HOUR
    record(conn, now, oldest_transcript_at=now - HOUR)
    assert recorded(conn, "msg_all") == {"2026-11-28": (1, 1), "2026-11-29": (1, 0)}, "one transcript, written today"
    record(conn, now, oldest_transcript_at=T0 + DAY)
    assert recorded(conn, "msg_all") == {"2026-11-27": (1, 1), "2026-11-28": (1, 1), "2026-11-29": (1, 0)}
    record(conn, now, oldest_transcript_at=None)
    assert len(recorded(conn, "msg_all")) == 3
    assert recorded(conn, "q_typed") == {f"2026-11-{26 + n}": (1, int(n < 3)) for n in range(4)}, (
        "the database keeps every day, each frozen after it ends"
    )
    assert recorded(conn, "pr_opened") == {}, "no GitHub read yet: blank, not 0"


def test_a_day_of_github_lines_stays_open_until_github_was_read_after_it_froze(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_message(conn, 1, T0 + HOUR)
    now = T0 + 2 * DAY + 5 * HOUR
    first = OwnerPr(created_at=T0 + HOUR, merged_at=None, closed_at=None, loc=1200)
    record(conn, now, PrCache({"o/r#1": first}, fetched_at=T0 + DAY + HOUR // 2, incomplete="capped"))
    assert recorded(conn, "pr_opened")["2026-11-26"] == (1, 0), "read before the day's freeze time"
    second = OwnerPr(created_at=T0 + 2 * HOUR, merged_at=None, closed_at=None, loc=10)
    record(conn, now, PrCache({"o/r#1": first, "o/r#2": second}, fetched_at=T0 + DAY + 2 * HOUR))
    assert recorded(conn, "pr_opened")["2026-11-26"] == (2, 1), "a later read corrects it and freezes it"
    assert recorded(conn, "loc_written")["2026-11-26"] == (1210, 1)
    assert recorded(conn, "pr_opened")["2026-11-27"] == (0, 0), "read before this day's freeze time"
    record(conn, now, PrCache({"o/r#3": second}, fetched_at=now))
    assert recorded(conn, "pr_opened")["2026-11-26"] == (2, 1), "a PR GitHub stops returning stays counted"
    assert recorded(conn, "loc_written")["2026-11-26"] == (1210, 1)
    assert recorded(conn, "pr_opened")["2026-11-27"] == (0, 1)
    assert recorded(conn, "pr_opened")["2026-11-28"] == (0, 0), "today stays open"


def test_a_capped_github_read_after_the_hour_does_not_freeze_a_day(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_message(conn, 1, T0 + HOUR)
    now = T0 + 2 * DAY + 5 * HOUR
    first = OwnerPr(created_at=T0 + HOUR, merged_at=None, closed_at=None, loc=7)
    second = OwnerPr(created_at=T0 + 2 * HOUR, merged_at=None, closed_at=None, loc=3)
    record(conn, now, PrCache({"o/r#1": first}, fetched_at=now, incomplete="capped"))
    assert recorded(conn, "pr_opened")["2026-11-26"] == (1, 0)
    record(conn, now, PrCache({"o/r#1": first, "o/r#2": second}, fetched_at=now))
    assert recorded(conn, "pr_opened")["2026-11-26"] == (2, 1)


def test_a_blank_value_does_not_delete_a_frozen_row(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_message(conn, 1, T0 + HOUR)
    now = T0 + 2 * DAY + 5 * HOUR
    pr = OwnerPr(created_at=T0 + HOUR, merged_at=None, closed_at=None, loc=7)
    record(conn, now, PrCache({"o/r#1": pr}, fetched_at=now))
    with transaction(conn):
        conn.execute("UPDATE daily_stats SET value = 5 WHERE line_key = 'q_typed'")
    stats = count_stats(conn, CONFIG, now, PromptReader().read, lambda _: PrCache(fetched_at=now))
    for line in cast(list[dict[str, Any]], stats["lines"]):
        line["values"] = [None] * len(cast(list[object], line["values"]))
    with transaction(conn):
        record_daily_stats(conn, CONFIG, stats, now, 0)
    assert recorded(conn, "pr_opened")["2026-11-26"] == (1, 1)


def test_other_groups_freeze_an_hour_after_their_day_ends(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_message(conn, 1, T0 + HOUR)
        add_item(conn, answer="mine", answered_at=T0 + HOUR)
        add_item(conn, answer="mine", answered_at=T0 + DAY + HOUR)
    record(conn, T0 + DAY + 2 * HOUR, PrCache(fetched_at=T0 + DAY + 2 * HOUR))
    assert recorded(conn, "q_typed") == {"2026-11-26": (1, 1), "2026-11-27": (1, 0)}
    assert recorded(conn, "q_answered") == {"2026-11-26": (1, 1), "2026-11-27": (1, 0)}


def stats_page_data(state: DashboardState, period: str = "day") -> dict[str, Any]:
    page = state.stats_page(period)
    return json.loads(page.split("const DATA = ", 1)[1].split(";\n", 1)[0])


class FakePrStore:
    def view(self, config: Config, since: int, now: int) -> PrCache:
        return PrCache({"o/r#1": OwnerPr(T0 + HOUR, None, None, 10)}, fetched_at=T0 + DAY + 2 * HOUR)


def test_with_stats_from_daily_stats_the_page_reads_only_the_table_and_off_it_counts_the_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, virtual_clock: Any
) -> None:
    projects = tmp_path / "projects"
    (projects / "p").mkdir(parents=True)
    transcript = projects / "p" / "c.jsonl"
    transcript.write_bytes(b"")
    os.utime(transcript, (T0 / 1000, T0 / 1000))
    monkeypatch.setenv("BRIDGE_CLAUDE_PROJECTS_DIR", str(projects))
    with connect(db_path()) as c, transaction(c):
        add_tab(c, "aide", "t-aide")
        add_message(c, 1, T0 + HOUR)
        add_message(c, 2, T0 + DAY + HOUR)
    monkeypatch.setattr("bridge.serve.now_ms", lambda: T0 + DAY + 3 * HOUR)
    state = DashboardState(replace(CONFIG, stats_from_daily_stats=True))
    state._prs = FakePrStore()  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    state.record_stats_once()

    def fail_on_read(*_: object) -> Any:
        raise AssertionError("the page read a source")

    monkeypatch.setattr(owner_stats, "find_transcripts", fail_on_read)
    monkeypatch.setattr(owner_stats, "count_dashboard_messages", fail_on_read)
    state._prs = fail_on_read  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    with connect(db_path()) as c, transaction(c):
        add_message(c, 3, T0 + DAY + 2 * HOUR)
    data = stats_page_data(state)
    by_key = {line["key"]: line for line in data["lines"]}
    assert data["days"] == ["2026-11-26", "2026-11-27"]
    assert by_key["msg_all"]["values"] == [1, 1], "the message sent after the recording waits for the next one"
    week = stats_page_data(state, "week")
    assert week["period"] == "week" and week["period_labels"] == ["Nov 22 - Nov 28, to date"], (
        "a week reads the table too"
    )
    assert {line["key"]: line for line in week["lines"]}["msg_all"]["values"] == [2]
    assert by_key["pr_opened"]["values"] == [1, 0]
    assert by_key["loc_written"]["values"] == [0.01, 0]
    assert data["github"]["fetched_at"] == T0 + DAY + 2 * HOUR
    monkeypatch.setattr(owner_stats, "count_dashboard_messages", count_dashboard_messages)
    monkeypatch.setattr(owner_stats, "find_transcripts", find_transcripts)
    off = DashboardState(CONFIG)
    off._prs = FakePrStore()  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    monkeypatch.setattr("bridge.serve.map_daily_stats_to_page", fail_on_read)
    by_key = {line["key"]: line for line in stats_page_data(off)["lines"]}
    assert by_key["msg_all"]["values"] == [1, 2]


def test_the_page_texts_say_how_its_numbers_are_read_with_the_setting_on_and_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_lines(*_: object) -> dict[str, object]:
        return {"lines": []}

    monkeypatch.setattr("bridge.serve.map_daily_stats_to_page", no_lines)
    monkeypatch.setattr("bridge.serve.map_db_to_stats", no_lines)
    on = DashboardState(replace(CONFIG, stats_from_daily_stats=True)).stats_page()
    off = DashboardState(CONFIG).stats_page()
    for today, recorded in STATS_PAGE_TEXTS_FROM_DAILY_STATS:
        assert today in off and recorded not in off
        assert recorded in on and today not in on


def tokens_json(*rows: Mapping[str, object]) -> str:
    return json.dumps([{"input": 1, "cache_creation": 2, "cache_read": 3, "output": 4, **row} for row in rows])


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("{", "not JSON"),
        ('{"day": "2026-11-26"}', "a JSON list"),
        (tokens_json({"day": "11/26", "engine": "claude", "model": "m"}), "YYYY-MM-DD"),
        (tokens_json({"day": "2026-02-30", "engine": "claude", "model": "m"}), "no such day"),
        (tokens_json({"day": "2026-11-26", "engine": "Claude", "model": "m"}), "engine"),
        (tokens_json({"day": "2026-11-26", "engine": "claude", "model": "a b"}), "model"),
        (tokens_json({"day": "2026-11-26", "engine": "claude", "model": "m", "output": -1}), "output must be"),
        (tokens_json({"day": "2026-11-26", "engine": "claude", "model": "m", "input": True}), "input must be"),
        (tokens_json({"day": "2026-11-26", "engine": "claude", "model": "m", "cache_read": 1.5}), "cache_read"),
        (
            tokens_json(*[{"day": "2026-11-26", "engine": "claude", "model": "m"}] * 2),
            "2026-11-26 claude m comes twice",
        ),
    ],
)
def test_token_input_that_is_not_well_formed_is_refused_with_its_reason(text: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        map_json_to_day_tokens(text)


def record_tokens(
    c: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str, now: int
) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    monkeypatch.setattr("bridge.cli_guild.now_ms", lambda: now)
    assert cmd_stats_record_tokens(parse_args(["stats", "record-tokens"]), c, CONFIG) == 0
    return capsys.readouterr().out.strip()


def test_recorded_tokens_replace_their_day_until_it_freezes_and_a_frozen_day_is_left_as_it_was(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = tokens_json(
        {"day": "2026-11-26", "engine": "claude", "model": "opus"},
        {"day": "2026-11-26", "engine": "codex", "model": "gpt"},
    )
    assert record_tokens(conn, monkeypatch, capsys, first, T0 + DAY + HOUR // 2) == "recorded 1 days"
    keys = {str(r[0]) for r in conn.execute("SELECT line_key FROM daily_stats WHERE frozen = 0")}
    assert len(keys) == 8 and "tokens:codex:gpt:cache_read" in keys
    again = tokens_json({"day": "2026-11-26", "engine": "claude", "model": "opus", "output": 40})
    record_tokens(conn, monkeypatch, capsys, again, T0 + DAY + 2 * HOUR)
    rows = dict(conn.execute("SELECT line_key, value FROM daily_stats WHERE frozen = 1"))
    assert len(rows) == 4 and rows["tokens:claude:opus:output"] == 40, "the day's input is whole: codex's rows went"
    later = tokens_json(
        {"day": "2026-11-26", "engine": "claude", "model": "opus", "output": 99},
        {"day": "2026-11-27", "engine": "claude", "model": "opus"},
    )
    out = record_tokens(conn, monkeypatch, capsys, later, T0 + DAY + 3 * HOUR)
    assert out == "recorded 1 days; 1 frozen days left as they were"
    assert (
        conn.execute(
            "SELECT value FROM daily_stats WHERE line_key = 'tokens:claude:opus:output' AND day = ?", ("2026-11-26",)
        ).fetchone()[0]
        == 40
    )


def test_the_page_shows_tokens_in_millions_with_folds_per_engine_and_model(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        add_message(conn, 1, T0 + HOUR)
        record_daily_tokens(
            conn,
            CONFIG,
            [
                DayTokens("2026-11-26", "claude", "opus", (1_000_000, 500_000, 9_000_000, 250_000)),
                DayTokens("2026-11-26", "codex", "gpt", (2_000_000, 0, 4_000_000, 100_000)),
            ],
            T0 + HOUR,
        )
    data = map_daily_stats_to_page(conn, CONFIG, T0 + DAY + HOUR, {})
    tokens = {line["key"]: line for line in cast(list[dict[str, Any]], data["lines"]) if line["group"] == "Tokens"}
    assert list(tokens) == [
        "tokens_new", "tokens_output", "tokens_cache_read", "tokens_new:claude", "tokens_new:codex",
        "tokens_new:claude:opus", "tokens_new:codex:gpt",
    ]  # fmt: skip
    assert tokens["tokens_new"]["values"] == [3.85, None], "a day with no token row is blank"
    assert tokens["tokens_new"]["main"] and tokens["tokens_new"]["unit"] == "mtok"
    assert tokens["tokens_output"]["values"][0] == 0.35
    assert tokens["tokens_cache_read"]["values"][0] == 13
    assert tokens["tokens_new:codex"]["label"] == "Codex: new tokens"
    assert tokens["tokens_new:claude:opus"]["values"][0] == 1.75
    assert not [
        line
        for line in cast(
            list[dict[str, Any]],
            map_db_to_stats(conn, CONFIG, T0 + HOUR, PromptReader().read, lambda _: PrCache())["lines"],
        )
        if line["group"] == "Tokens"
    ], "only the recorded page shows tokens"


def test_tokens_recorded_before_the_first_message_or_with_no_message_still_show(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        record_daily_tokens(conn, CONFIG, [DayTokens("2026-11-26", "claude", "opus", (1_000_000, 0, 0, 0))], T0)
    data = map_daily_stats_to_page(conn, CONFIG, T0 + 2 * DAY, {})
    assert data["days"] == ["2026-11-26", "2026-11-27", "2026-11-28"]
    lines = cast(list[dict[str, Any]], data["lines"])
    assert [line["values"] for line in lines if line["key"] == "tokens_new"] == [[1, None, None]]
    with transaction(conn):
        add_message(conn, 1, T0 + DAY + HOUR)
    data = map_daily_stats_to_page(conn, CONFIG, T0 + 2 * DAY, {})
    tokens = [line for line in cast(list[dict[str, Any]], data["lines"]) if line["key"] == "tokens_new"]
    assert cast(list[str], data["days"])[0] == "2026-11-26" and tokens[0]["values"] == [1, None, None]


def test_weeks_run_sunday_to_saturday_and_months_by_calendar_with_blank_days_counted() -> None:
    days = list_days("2026-11-26", "2026-12-02")
    line: dict[str, object] = {"key": "pr_merged", "unit": "count", "values": [1.0, 2.0, None, 4.0, 5.0, 0.0, None]}
    hours: dict[str, object] = {"key": "q_hours", "unit": "hours", "values": [1.0] * 7}
    page, lines = map_day_page_to_period_page(days, [line, hours], "week")
    assert page["days"] == ["2026-11-22", "2026-11-29"], "Saturday 11-28 ends a week, Sunday 11-29 starts one"
    assert page["period_labels"] == ["Nov 22 - Nov 28", "Nov 29 - Dec 5, to date"]
    assert page["period_days"] == [7, 4], "the current week counts its days up to today"
    assert [line["key"] for line in lines] == ["pr_merged"], "a median per day is not summed"
    assert lines[0]["values"] == [3.0, 9.0]
    assert lines[0]["blank_days"] == [5, 1], "four days before the page's first day and one blank day; then one blank"
    page, lines = map_day_page_to_period_page(days, [line], "month")
    assert page["period_labels"] == ["Nov 2026", "Dec 2026, to date"]
    assert page["period_days"] == [30, 2]
    assert lines[0]["values"] == [12.0, 0.0] and lines[0]["blank_days"] == [26, 1]
    saturday = map_day_page_to_period_page(list_days("2026-11-29", "2026-12-05"), [], "week")[0]
    assert saturday["period_labels"] == ["Nov 29 - Dec 5, to date"], "today, its last day, still grows"
    blank: dict[str, object] = {"key": "comments", "unit": "count", "values": [None] * 7}
    assert map_day_page_to_period_page(days, [blank], "week")[1][0]["values"] == [None, None]


def test_the_page_groups_recorded_days_by_the_work_time_zone_and_scales_after_summing(conn: sqlite3.Connection) -> None:
    rows = [
        ("2026-11-28", "msg_all", 5),
        ("2026-11-29", "msg_all", 2),
        ("2026-11-27", "loc_merged", 1234),
        ("2026-11-28", "loc_merged", 1234),
        ("2026-11-28", "q_hours", 3),
    ]
    with transaction(conn):
        conn.executemany("INSERT INTO daily_stats VALUES (?, ?, ?, 0, 0)", rows)
    ahead_of_utc = Config(review_author="me", assistant_handle="aide", work_timezone="Asia/Tokyo")
    saturday_night_utc = T0 + 2 * DAY + 22 * HOUR + HOUR // 2
    data = map_daily_stats_to_page(conn, ahead_of_utc, saturday_night_utc, {}, "week")
    assert data["period"] == "week" and data["period_labels"] == ["Nov 22 - Nov 28", "Nov 29 - Dec 5, to date"]
    assert data["period_days"] == [7, 1], "07:30 on Sunday in the work time zone starts a new week"
    lines = {line["key"]: line for line in cast(list[dict[str, Any]], data["lines"])}
    assert lines["msg_all"]["values"] == [5, 2] and lines["msg_all"]["blank_days"] == [6, 0]
    assert lines["loc_merged"]["values"][0] == 2.47, "1234 + 1234 lines in thousands, not 1.23 + 1.23"
    assert "q_hours" not in lines
    day_page = map_daily_stats_to_page(conn, ahead_of_utc, saturday_night_utc, {})
    assert day_page["period"] == "day" and cast(list[str], day_page["period_labels"])[-2:] == ["11-28", "11-29"]
