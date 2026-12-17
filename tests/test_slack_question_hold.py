import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_reviews import CONFIG, REF, setup_reviewed_pr

from bridge.auto_merge import map_row_to_auto_merge_block
from bridge.db import transaction
from bridge.guard import SLACK_QUESTION_OPEN, find_merge_blocks, map_command_to_targets, map_merge_blocks_to_lines
from bridge.review_merge import store_merge_blocks
from bridge.review_post import run_review_post
from bridge.review_queue import map_db_to_reviews
from bridge.review_slack import (
    CONNECTOR,
    ReadState,
    SeenPost,
    SlackError,
    find_asked_ids,
    map_search_answer_to_page,
    map_thread_answer_to_repliers,
    read_open_questions,
    record_seen_posts,
    store_read_state,
)

OWNER = "UOWNER000001"
MIRA = "UMIRA0000001"
KAI = "UKAI00000001"
POST_TS = "1793622222.000222"
PR_LINK = "https://github.com/Org/app/pull/7"
NOW = 1_793_700_000_000
QUESTION = f"<{PR_LINK}|app#7> - Restores the setting <@{MIRA}|Mira Lane> could you please check if this is relevant?"
CONFIG_Q = replace(CONFIG, review_owner_slack_id=OWNER, review_mention_people=(("Mira", MIRA),), review_channel_id="C1")


def post(text: str, author: str | None = OWNER) -> SeenPost:
    return SeenPost(POST_TS, text, "https://acme.slack.com/archives/C1/p1793622222000222", author)


def setup(tmp_path: Path, text: str, author: str | None = OWNER) -> Any:
    conn = setup_reviewed_pr(tmp_path, approved_by=("mira",))
    with transaction(conn):
        record_seen_posts(conn, CONFIG_Q, [post(text, author)], NOW)
        store_merge_blocks(conn, CONFIG_Q)
    return conn


def view(conn: Any) -> dict[str, Any]:
    prs = map_db_to_reviews(conn, CONFIG_Q, NOW)["prs"]
    return prs[0]  # type: ignore[index]


def read(conn: Any, repliers: set[str] | Exception) -> None:
    def read_thread(channel: str, ts: str) -> set[str]:
        assert (channel, ts) == ("C1", POST_TS)
        if isinstance(repliers, Exception):
            raise repliers
        return repliers

    read_open_questions(conn, CONFIG_Q, read_thread, NOW)


def test_the_owners_question_to_a_colleague_holds_the_merge_until_that_colleague_replies(tmp_path: Path) -> None:
    conn = setup(tmp_path, QUESTION)
    held = view(conn)
    assert held["merge_path"] is None
    assert held["slack_question"] == "waiting for Mira's reply to the question in Slack"
    assert held["approval_left"] == SLACK_QUESTION_OPEN
    assert held["merge_ok_needs"] == held["slack_question"]
    read(conn, {MIRA})
    assert view(conn)["merge_path"] == "ready"


def test_a_reply_from_someone_not_asked_does_not_release_the_hold(tmp_path: Path) -> None:
    conn = setup(tmp_path, QUESTION)
    read(conn, {KAI, OWNER})
    assert view(conn)["merge_path"] is None
    read(conn, {KAI, MIRA})
    assert view(conn)["merge_path"] == "ready"


@pytest.mark.parametrize(
    ("text", "author"),
    [
        (f"<{PR_LINK}> - direct <@{MIRA}|Mira> take a look", OWNER),
        (f"<{PR_LINK}> - direct, no mention at all?", OWNER),
        (f"<{PR_LINK}> - direct <@{MIRA}|Mira> could you check this?", KAI),
        (f"<{PR_LINK}> - direct <@{MIRA}|Mira> could you check this?", None),
        (f"<{PR_LINK}?diff=split> - direct <@{MIRA}|Mira> take a look", OWNER),
        (f"> <{PR_LINK}> - direct <@{MIRA}|Mira> take a look\n> *Sent using* <@UAPP00000001|Claude> why?", OWNER),
        (f"<{PR_LINK}> - direct <@{OWNER}|Owner> is it fine?", OWNER),
    ],
)
def test_a_post_that_is_not_the_owners_question_to_someone_else_holds_nothing(
    tmp_path: Path, text: str, author: str | None
) -> None:
    conn = setup(tmp_path, text, author)
    assert view(conn)["slack_question"] is None and view(conn)["merge_path"] == "ready"
    assert find_asked_ids(CONFIG_Q, post(text, author)) == []


def test_a_thread_read_that_fails_keeps_the_hold_and_the_next_pass_retries(tmp_path: Path) -> None:
    conn = setup(tmp_path, QUESTION)
    with transaction(conn):
        store_read_state(conn, ReadState(CONNECTOR))
    read(conn, SlackError("the thread read timed out"))
    assert view(conn)["merge_path"] is None
    assert "thread read failed" in conn.execute("SELECT error FROM slack_read WHERE id = 1").fetchone()[0]
    read(conn, {MIRA})
    assert view(conn)["merge_path"] == "ready"


def test_no_owner_id_in_the_config_holds_nothing(tmp_path: Path) -> None:
    assert find_asked_ids(replace(CONFIG_Q, review_owner_slack_id=""), post(QUESTION)) == []


def test_an_unknown_colleague_is_named_by_slack_id_and_either_asked_colleague_releases(tmp_path: Path) -> None:
    conn = setup(tmp_path, f"{QUESTION} <@{KAI}|Kai> and you?")
    assert view(conn)["slack_question"] == f"waiting for Mira or {KAI}'s reply to the question in Slack"
    read(conn, {KAI})
    assert view(conn)["merge_path"] == "ready"


def test_a_post_found_again_keeps_its_answer_and_an_earlier_post_starts_over(tmp_path: Path) -> None:
    conn = setup(tmp_path, QUESTION)
    read(conn, {MIRA})
    with transaction(conn):
        record_seen_posts(conn, CONFIG_Q, [post(QUESTION)], NOW)
    assert conn.execute("SELECT answered_at FROM review_slack_posts").fetchone()[0] is not None
    earlier = SeenPost("1793600000.000001", QUESTION, None, OWNER)
    with transaction(conn):
        record_seen_posts(conn, CONFIG_Q, [earlier], NOW)
    row = conn.execute("SELECT ts, answered_at FROM review_slack_posts").fetchone()
    assert (row[0], row[1]) == ("1793600000.000001", None)


def test_the_merge_guard_and_auto_merge_refuse_while_the_question_is_open(tmp_path: Path) -> None:
    from test_guard import repo

    conn = setup_reviewed_pr(
        tmp_path, ref="pr:Acme/Web#12", repo="Acme/Web", number=12, head="feat/x", approved_by=("mira",)
    )
    text = QUESTION.replace(PR_LINK, "https://github.com/Acme/Web/pull/12")
    with transaction(conn):
        record_seen_posts(conn, CONFIG_Q, [post(text)], NOW)
        store_merge_blocks(conn, CONFIG_Q)
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
    targets = map_command_to_targets("gh pr merge 12", str(repo(tmp_path / "web")))
    [refused] = find_merge_blocks(conn, CONFIG_Q, targets, 1000 + 1)
    assert SLACK_QUESTION_OPEN in refused.waits
    [line] = map_merge_blocks_to_lines([refused], "the owner", "The owner")
    assert "waiting for Mira's reply to the question in Slack" in line
    row = conn.execute("SELECT * FROM review_prs").fetchone()
    assert map_row_to_auto_merge_block(CONFIG_Q, row) == "waiting for Mira's reply to the question in Slack"


SEARCH_RESULT = (
    "### Result 1 of 1\nChannel: #reviews (ID: C1)\nFrom: Sam <sam@example.com> (ID: UOWNER000001) \n"
    "Time: 2026-11-02 09:18:31 UTC\nMessage_ts: 1793611111.000111\nReply count: 1\n"
    "Permalink: [link](https://acme.slack.com/archives/C1/p1793611111000111)\nText: \n> <https://github.com/Org/app/pull/7>"
    " <@UMIRA0000001|Mira> fine?\n> *Sent using* <@UAPP00000001|Claude>\n"
)


def test_a_search_result_carries_its_author_from_its_own_head() -> None:
    answer = json.dumps({"results": SEARCH_RESULT, "pagination_info": "End of results"})
    [found] = map_search_answer_to_page(answer, "C1", 1793600000, NOW).posts
    assert found.author == OWNER
    assert find_asked_ids(CONFIG_Q, found) == [MIRA]


THREAD = (
    "Channel: #reviews (C1)\n\n=== THREAD PARENT MESSAGE ===\nFrom: Sam <sam@example.com> (UOWNER000001)\n"
    "Time: 2026-11-02 09:18:31 UTC\nMessage TS: 1793611111.000111\n> asks <@UMIRA0000001|Mira> fine?\n\n"
    "=== THREAD REPLIES (2 of 2 replies) ===\n\n--- Reply 1 of 2 ---\nFrom: Kai <kai@example.com> (UKAI00000001)\n"
    "Time: 2026-11-02 09:20:00 UTC\nMessage TS: 1793611200.000001\n> not me\n"
    "> --- Reply 2 of 2 ---\n> From: Mira (UMIRA0000001)\n> Time: x\n> Message TS: 1793611300.000001\n\n"
)


def test_only_a_real_reply_head_counts_as_a_reply() -> None:
    answer = json.dumps({"messages": THREAD, "pagination_info": "End"})
    assert map_thread_answer_to_repliers(answer, "1793611111.000111") == {KAI}
    with pytest.raises(SlackError):
        map_thread_answer_to_repliers("not json", "1793611111.000111")
    with pytest.raises(SlackError):
        map_thread_answer_to_repliers(json.dumps({"error": "x"}), "1793611111.000111")


def test_questions_whose_reads_fail_take_turns_with_the_rest(tmp_path: Path) -> None:
    conn = setup_reviewed_pr(tmp_path, approved_by=("mira",))
    with transaction(conn):
        conn.execute("CREATE TEMP TABLE copy AS SELECT * FROM review_prs")
        conn.execute("UPDATE copy SET ref = 'pr:Org/app#8', number = 8")
        conn.execute("INSERT INTO review_prs SELECT * FROM copy")
        for number in (7, 8):
            conn.execute(
                "INSERT OR REPLACE INTO review_slack_posts (repo, number, ts, seen_at, asked_ids) "
                "VALUES ('org/app', ?, ?, 1, ?)",
                (number, f"17936{number}0000.000001", json.dumps([MIRA])),
            )
    asked: list[str] = []

    def failing(channel: str, ts: str) -> set[str]:
        asked.append(ts)
        raise SlackError("gone")

    with mock.patch("bridge.review_slack.THREAD_READS_MAX", 1):
        for now in (NOW, NOW + 1):
            read_open_questions(conn, CONFIG_Q, failing, now)
    assert len(set(asked)) == 2


def test_a_question_in_a_post_bridge_sent_holds_before_any_channel_read(tmp_path: Path) -> None:
    from test_review_post import add_sentence
    from test_reviews import add_session

    from bridge.review_post import POSTED, SendOutcome, advance_posts, record_publish

    conn = setup_reviewed_pr(tmp_path, approved_by=("mira",))
    add_sentence(conn)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        record_publish(conn, CONFIG_Q, REF, "sam", 1000, False, (MIRA,), "could you check this?")
        assert advance_posts(conn, CONFIG_Q, 1000)[0] == [REF]
    link = "https://acme.slack.com/archives/C1/p1793622222000222"
    live = replace(CONFIG_Q, review_post_dry_run=False)
    with mock.patch("bridge.review_post.send_to_slack", return_value=SendOutcome(POSTED, link, None)):
        run_review_post(conn, live, REF)
    held = view(conn)
    assert held["merge_path"] is None
    assert held["slack_question"] == "waiting for Mira's reply to the question in Slack"
    read(conn, {MIRA})
    assert view(conn)["merge_path"] == "ready"
