import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from test_reviews import CONFIG, make_pr, setup_pr

from bridge.db import transaction
from bridge.review_digest import backfill_audiences, build_digest, map_post_to_audience
from bridge.review_post import map_pr_to_slack_text, record_post_choice
from bridge.reviews import store_open_prs

NOW = 1_793_700_000_000
CONFIG_PEOPLE = replace(CONFIG, review_mention_people=(("Kai", "U01AAAA0001"), ("Nina", "U01BBBB0002")))
URL = "https://github.com/Org/app/pull/7"


def publish(conn: Any, number: int, **cols: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in ("reviewed_at", "post_state", "post_at", *cols))
    conn.execute(f"UPDATE review_prs SET {sets} WHERE number = ?", (600, "external", 700, *cols.values(), number))


def seed(tmp_path: Path) -> Any:
    conn = setup_pr(tmp_path, title="Add the thing KEY-1", head="dev/key-1")
    with transaction(conn):
        store_open_prs(
            conn,
            [
                make_pr(
                    ref="pr:Org/app#8",
                    number=8,
                    title="Child of seven",
                    url="https://github.com/Org/app/pull/8",
                    stack_parent="pr:Org/app#7",
                    head="dev/key-1-b",
                ),
                make_pr(
                    ref="pr:Org/app#9",
                    number=9,
                    title="Approved one",
                    url="https://github.com/Org/app/pull/9",
                    approved_by=("kai",),
                ),
                make_pr(ref="pr:Org/app#10", number=10, title="Lonely", url="https://github.com/Org/app/pull/10"),
                make_pr(ref="pr:Org/app#11", number=11, title="Unpublished", url="https://github.com/Org/app/pull/11"),
            ],
            500,
        )
        for n in (7, 8, 9, 10):
            publish(conn, n)
        record_post_choice(conn, "pr:Org/app#7", True, ("U01AAAA0001", "U01CCCC0003"))
        record_post_choice(conn, "pr:Org/app#8", False, ())
    return conn


def test_the_digest_lists_published_unsettled_prs_by_issue_with_stacks_and_audiences(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    lines = build_digest(conn, replace(CONFIG_PEOPLE, issue_prefixes=("KEY",)), NOW).splitlines()
    assert lines == [
        "*KEY-1*",
        f"<{URL}|app#7> - Add the thing KEY-1 - direct @Kai @U01CCCC0003",
        "<https://github.com/Org/app/pull/8|app#8> - Child of seven (on #7) - channel",
        "*no issue*",
        "<https://github.com/Org/app/pull/10|app#10> - Lonely - audience unknown",
    ]


def test_a_pr_with_changes_requested_or_no_post_is_left_out_and_an_empty_digest_says_so(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute(
            "INSERT INTO review_comments (ref, comment_id, created_at, body, url, author, state) "
            "VALUES ('pr:Org/app#10', 'c1', 900, '', 'u', 'kai', 'CHANGES_REQUESTED')"
        )
        conn.execute("UPDATE review_prs SET post_state = NULL WHERE number IN (7, 8)")
    assert build_digest(conn, CONFIG_PEOPLE, NOW) == "Nothing waiting."


def test_a_post_reads_back_as_its_audience() -> None:
    text = map_pr_to_slack_text(URL, "adds a thing", True, ["U01AAAA0001", "U01BBBB0002"], "please look")
    assert map_post_to_audience(text) == (True, ["U01AAAA0001", "U01BBBB0002"])
    assert map_post_to_audience(map_pr_to_slack_text(URL, "adds a thing", False, [])) == (False, [])


def test_the_backfill_fills_each_prs_audience_from_its_earliest_post_once(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET post_mentions = NULL, post_direct = NULL")
        conn.execute("UPDATE review_prs SET post_seen_at = 700")
    pages = [
        {
            "messages": [
                {"ts": "5.000002", "text": f"<{URL}> - again <@U01BBBB0002>"},
                {"ts": "5.000001", "text": map_pr_to_slack_text(URL, "adds", True, ["U01AAAA0001"])},
                {"ts": "4.000001", "text": "<https://github.com/Org/app/pull/8> - Child of seven"},
            ],
            "has_more": False,
        }
    ]
    asked: list[str] = []

    def fetch(method: str, params: dict[str, str]) -> dict[str, Any]:
        asked.append(method)
        return {"url": "https://acme.slack.com/"} if method == "auth.test" else pages[0]

    out = backfill_audiences(conn, CONFIG_PEOPLE, NOW, fetch)
    assert out == "read 3 posts, filled 2 PRs, 2 still without an audience"
    rows = {r["number"]: (r["post_direct"], r["post_mentions"]) for r in conn.execute("SELECT * FROM review_prs")}
    assert rows[7] == (1, json.dumps(["U01AAAA0001"])) and rows[8] == (0, "[]") and rows[10] == (None, None)
    again = backfill_audiences(conn, CONFIG_PEOPLE, NOW, fetch)
    assert again.startswith("read 3 posts, filled 0 PRs")


def test_the_backfill_leaves_a_recorded_audience_and_a_pr_bridge_may_still_ask_reviewers_for(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET post_state = 'posted', post_seen_at = NULL, reviewers_told_at = NULL")
        conn.execute("UPDATE review_prs SET post_mentions = NULL, post_direct = NULL WHERE number = 8")
    page = {"messages": [{"ts": "5.000001", "text": f"<{URL}> - x - direct"}], "has_more": False}

    def fetch(method: str, params: dict[str, str]) -> dict[str, Any]:
        return {"url": "https://acme.slack.com/"} if method == "auth.test" else page

    backfill_audiences(conn, CONFIG_PEOPLE, NOW, fetch)
    row = conn.execute("SELECT post_direct, post_mentions FROM review_prs WHERE number = 7").fetchone()
    assert (row[0], row[1]) == (1, json.dumps(["U01AAAA0001", "U01CCCC0003"]))
