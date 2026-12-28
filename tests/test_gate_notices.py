import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_reviews import CONFIG, add_answered_changes_request, add_lead, add_session, make_pr, setup_pr

from bridge import asks, pages
from bridge.asks import add_ask
from bridge.db import transaction
from bridge.review_classify import HOUR_MS
from bridge.review_notices import tell_aged_drafts, tell_open_gates, tell_stale_drafts, tell_stale_list
from bridge.review_queue import map_db_to_reviews
from bridge.review_stacks import map_prs_to_dependencies, store_dependencies
from bridge.reviews import store_open_prs

DAY_MS = 24 * HOUR_MS
ALL_ON = replace(CONFIG, review_gate_reminders=True, review_gate_list=True, review_stale_drafts=True)


def run(conn: Any, config: Any, now: int, **changes: Any) -> list[tuple[str, str]]:
    """One poll's notices of this change: (to whom, what), after storing the PR as changed."""
    with transaction(conn):
        if changes:
            store_open_prs(conn, [make_pr(**changes)], now)
        sent = [
            *tell_open_gates(conn, config, now),
            *tell_stale_list(conn, config, now),
            *tell_stale_drafts(conn, config, now),
        ]
    return [
        (recipient.handle, str(conn.execute("SELECT body FROM messages WHERE id = ?", (message_id,)).fetchone()[0]))
        for message_id, recipient in sent
    ]


def setup_red_pr(tmp_path: Path) -> Any:
    conn = setup_pr(tmp_path, checks="FAILURE", bot_cleared=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        add_session(conn, "c-aide", "aide")
    return conn


def test_with_every_key_off_no_gate_or_draft_is_told_again(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    told = [run(conn, CONFIG, at) for at in (1000, 1000 + 5 * HOUR_MS, 1000 + 2 * DAY_MS, 1000 + 30 * DAY_MS)]
    with transaction(conn):
        store_open_prs(conn, [make_pr(draft=True)], 2000)
    told.append(run(conn, CONFIG, 1000 + 30 * DAY_MS))
    assert told == [[], [], [], [], []]
    assert conn.execute("SELECT count(*) FROM signal_posts").fetchone()[0] == 0


def test_a_gate_is_told_to_its_owner_again_after_4_h_then_at_most_once_a_day(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_reminders=True)
    times = [0, 4 * HOUR_MS - 1, 4 * HOUR_MS, 5 * HOUR_MS, 28 * HOUR_MS - 1, 28 * HOUR_MS, 30 * HOUR_MS, 52 * HOUR_MS]
    told = {at: run(conn, config, 1000 + at) for at in times}
    assert {at: len(sent) for at, sent in told.items()} == {
        0: 0, 4 * HOUR_MS - 1: 0, 4 * HOUR_MS: 1, 5 * HOUR_MS: 0,
        28 * HOUR_MS - 1: 0, 28 * HOUR_MS: 1, 30 * HOUR_MS: 0, 52 * HOUR_MS: 1,
    }  # fmt: skip
    assert told[4 * HOUR_MS] == [
        (
            "worker",
            "Ready on GitHub but still out of the owner's review order; clear what holds each and it gets a place. "
            "bridge reminds you once a day while it stays:\n"
            "- https://github.com/Org/app/pull/7 (T): waits for CI (failure), 4h",
        )
    ]


def test_a_fixed_gate_is_not_told_again_and_one_back_later_starts_its_clock_over(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_reminders=True)
    run(conn, config, 1000)
    fixed = [
        run(conn, config, 1000 + HOUR_MS, checks="SUCCESS", bot_cleared=True),
        run(conn, config, 1000 + 5 * HOUR_MS),
    ]
    assert conn.execute("SELECT count(*) FROM signal_posts WHERE key LIKE 'gate-%'").fetchone()[0] == 0
    red_again = run(conn, config, 1000 + 6 * HOUR_MS, checks="FAILURE", bot_cleared=True)
    soon = run(conn, config, 1000 + 9 * HOUR_MS)
    due = run(conn, config, 1000 + 10 * HOUR_MS)
    assert fixed == [[], []] and red_again == [] and soon == []
    assert len(due) == 1


def test_a_gate_that_changes_words_is_a_new_gate(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_reminders=True)
    run(conn, config, 1000)
    ci_error = run(conn, config, 1000 + 3 * HOUR_MS, checks="ERROR", bot_cleared=True)
    old_clock = run(conn, config, 1000 + 4 * HOUR_MS)
    new_clock = run(conn, config, 1000 + 7 * HOUR_MS)
    assert ci_error == [] and old_clock == []
    assert len(new_clock) == 1 and "waits for CI (error), 4h" in new_clock[0][1]


def test_a_pr_with_no_owner_waits_for_one_and_drafts_have_no_gate(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, checks="FAILURE", bot_cleared=True)
    config = replace(CONFIG, review_gate_reminders=True)
    run(conn, config, 1000)
    unowned = run(conn, config, 1000 + 5 * HOUR_MS)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    owned = run(conn, config, 1000 + 6 * HOUR_MS)
    as_draft = run(conn, config, 1000 + 40 * HOUR_MS, draft=True, checks="FAILURE", bot_cleared=True)
    assert unowned == [] and len(owned) == 1 and as_draft == []


def test_one_reminder_per_owner_lists_each_of_their_prs(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_reminders=True)
    with transaction(conn):
        store_open_prs(
            conn,
            [
                make_pr(checks="FAILURE", bot_cleared=True),
                make_pr(ref="pr:Org/app#8", number=8, title="U", url="https://x/8", checks="FAILURE", bot_cleared=True),
            ],
            900,
        )
    run(conn, config, 1000)
    told = run(conn, config, 1000 + 4 * HOUR_MS)
    assert len(told) == 1
    assert "pull/7 (T): waits for CI" in told[0][1] and "https://x/8 (U): waits for CI" in told[0][1]


def test_the_assistant_gets_one_list_a_day_of_gates_open_over_24_h(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_list=True)
    times = [0, 24 * HOUR_MS - 1, 24 * HOUR_MS, 30 * HOUR_MS, 48 * HOUR_MS - 1, 48 * HOUR_MS]
    told = {at: run(conn, config, 1000 + at) for at in times}
    assert {at: len(sent) for at, sent in told.items()} == {
        0: 0, 24 * HOUR_MS - 1: 0, 24 * HOUR_MS: 1, 30 * HOUR_MS: 0, 48 * HOUR_MS - 1: 0, 48 * HOUR_MS: 1,
    }  # fmt: skip
    assert told[24 * HOUR_MS] == [
        (
            "aide",
            "PRs ready on GitHub but held out of the owner's review order for over 24 h:\n"
            "- https://github.com/Org/app/pull/7, owner worker: waits for CI (failure), 24h",
        )
    ]
    run(conn, config, 1000 + 50 * HOUR_MS, checks="SUCCESS", bot_cleared=True)
    assert run(conn, config, 1000 + 80 * HOUR_MS) == [], "nothing open: no list"


def test_the_daily_list_names_prs_waiting_over_24_h_on_a_colleague_to_re_review(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, bot_cleared=True, approved_by=("ann",), changes_requested_by=("cy",))
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        add_session(conn, "c-aide", "aide")
        add_answered_changes_request(conn, "pr:Org/app#7", "cy", 2000, 3000)
    config = replace(CONFIG, review_gate_list=True)
    assert run(conn, config, 3000 + DAY_MS - 1) == []
    assert run(conn, config, 3000 + 3 * DAY_MS) == [
        (
            "aide",
            "PRs waiting over 24 h on a colleague to re-review a changes request we answered:\n"
            "- https://github.com/Org/app/pull/7 (T), owner worker: waiting on cy to re-review, 3d",
        )
    ]
    with transaction(conn):
        conn.execute("UPDATE review_prs SET merge_path = 'ready'")
    assert run(conn, config, 3000 + 5 * DAY_MS) == [], "GitHub lets it merge: the request does not block it"


def test_a_long_list_fits_one_message_and_counts_the_rest(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_list=True)
    prs = [
        make_pr(ref=f"pr:Org/app#{n}", number=n, title="T" * 100, url=f"https://x/{n}", checks="FAILURE")
        for n in range(10, 70)
    ]
    with transaction(conn):
        store_open_prs(conn, prs, 900)
    run(conn, config, 1000)
    [(_, body)] = run(conn, config, 1000 + DAY_MS)
    assert len(body) <= 2000 and body.endswith(" more: guild review list shows every one")


def test_a_gate_too_long_for_one_message_is_cut_and_told_once(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, checks="X" * 3000, bot_cleared=True)
    config = replace(CONFIG, review_gate_reminders=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    run(conn, config, 1000)
    [(_, body)] = run(conn, config, 1000 + 4 * HOUR_MS)
    assert "https://github.com/Org/app/pull/7 (T): waits for CI (xxx" in body and body.endswith("…, 4h")
    assert run(conn, config, 1000 + 5 * HOUR_MS) == []


def test_ci_still_running_after_4_h_is_a_gate_too(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, checks="PENDING", bot_cleared=True)
    config = replace(CONFIG, review_gate_reminders=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    run(conn, config, 1000)
    [(_, body)] = run(conn, config, 1000 + 4 * HOUR_MS)
    assert "waits for CI (pending), 4h" in body


def iso(at_ms: int) -> str:
    return datetime.fromtimestamp(at_ms / 1000, UTC).isoformat()


def test_a_draft_untouched_for_7_days_is_told_once_to_its_lead(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, draft=True, updated_at=iso(1000))
    config = replace(CONFIG, review_stale_drafts=True)
    with transaction(conn):
        add_lead(conn, "Alex", "s-alex")
        add_session(conn, "c-lead", "alex", surface="s-alex", session="tab-alex")
        add_session(conn, "c1", "worker", branch="dev/x", session="tab-worker")
        conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('tab-worker', 'tab-alex')")
    same = {"draft": True, "updated_at": iso(1000)}
    early = run(conn, config, 1000 + 7 * DAY_MS - 1, **same)
    stale = run(conn, config, 1000 + 7 * DAY_MS, **same)
    again = run(conn, config, 1000 + 20 * DAY_MS, **same)
    assert early == [] and again == []
    assert stale == [
        (
            "alex",
            "These GitHub drafts have had no push, comment or edit for 7 days or more. Finish each and mark it ready "
            "(gh pr ready <url>), or close it with a one-line reason:\n"
            "- https://github.com/Org/app/pull/7 (T): 7d",
        )
    ]


def test_a_draft_is_not_judged_while_github_reads_fail(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, draft=True, updated_at=iso(1000))
    config = replace(CONFIG, review_stale_drafts=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    read_a_day_ago = 8 * DAY_MS
    with transaction(conn):
        store_open_prs(conn, [make_pr(draft=True, updated_at=iso(1000))], read_a_day_ago)
    assert run(conn, config, read_a_day_ago + DAY_MS) == []
    assert len(run(conn, config, read_a_day_ago + DAY_MS, draft=True, updated_at=iso(1000))) == 1


def test_a_backport_or_a_draft_the_owner_reviewed_is_left_alone(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, draft=True, updated_at=iso(1000), base="release/1")
    config = replace(CONFIG, review_stale_drafts=True, backport_bases=("release/*",))
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    backport = run(conn, config, 8 * DAY_MS, draft=True, updated_at=iso(1000), base="release/1")
    with transaction(conn):
        conn.execute("UPDATE review_prs SET reviewed_at = 600")
    reviewed = run(conn, config, 8 * DAY_MS, draft=True, updated_at=iso(1000))
    assert backport == [] and reviewed == []


def test_a_push_of_an_old_commit_or_marking_it_ready_restarts_the_drafts_7_days(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, draft=True, updated_at=iso(1000))
    config = replace(CONFIG, review_stale_drafts=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    run(conn, config, 1000 + 7 * DAY_MS, draft=True, updated_at=iso(1000))
    pushed_at = 10 * DAY_MS
    pushed = {"draft": True, "head_oid": "a2", "commits": (("a2", 2 * DAY_MS),), "updated_at": iso(pushed_at)}
    after_push = run(conn, config, pushed_at + DAY_MS, **pushed)
    stale_again = run(conn, config, pushed_at + 7 * DAY_MS, **pushed)
    ready = run(conn, config, pushed_at + 8 * DAY_MS, **{**pushed, "draft": False})
    draft_again = run(conn, config, pushed_at + 9 * DAY_MS, **pushed)
    assert after_push == [] and ready == []
    assert [handle for handle, _ in stale_again] == ["worker"]
    assert [r[0] for r in conn.execute("SELECT key FROM signal_posts")] == ["stale-draft:pr:Org/app#7|a2"]
    assert [handle for handle, _ in draft_again] == ["worker"], "marked ready forgets what was told"


def test_each_gate_is_cut_so_a_pr_with_every_gate_is_shown_whole(tmp_path: Path) -> None:
    long = "X" * 3000
    conn = setup_pr(tmp_path, checks=long, bot_cleared=True, title="T" * 300)
    config = replace(CONFIG, review_gate_reminders=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        conn.execute("UPDATE review_prs SET usage_missing = 'off by default', loc = 500")
    run(conn, config, 1000)
    [(_, body)] = run(conn, config, 1000 + 4 * HOUR_MS)
    assert "no doc yet, 4h" in body and "How this will be used, 4h" in body
    assert run(conn, config, 1000 + 5 * HOUR_MS) == []


def add_stale_asks(conn: Any) -> None:
    with transaction(conn):
        for words, owner in (("ship the export", "alex"), ("fix login", "boris"), ("wait a", "alex"), ("new", "alex")):
            add_ask(conn, owner, "aide", words, "tab", [], 0)
        add_ask(conn, "alex", "aide", "paused", "tab", [], 0)
        add_ask(conn, "alex", "aide", "closed", "tab", [], 0)
        conn.execute("UPDATE asks SET wait_on = 'owner' WHERE words = 'wait a'")
        conn.execute("UPDATE asks SET updated_at = ? WHERE words = 'new'", (2 * DAY_MS,))
        conn.execute("UPDATE asks SET wait_until = ? WHERE words = 'paused'", (30 * DAY_MS,))
        conn.execute("UPDATE asks SET state = 'closed', closed_how = 'owner' WHERE words = 'closed'")
        conn.execute("UPDATE asks SET state = 'in_progress', updated_at = 1000 WHERE words = 'fix login'")


def test_the_daily_list_names_asks_with_no_change_for_3_days_and_groups_those_waiting(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    with transaction(conn):
        add_session(conn, "c-aide", "aide")
    add_stale_asks(conn)
    config = replace(CONFIG, ask_stale_list=True)
    assert run(conn, CONFIG, 4 * DAY_MS) == [], "key off: no list"
    told = run(conn, config, 4 * DAY_MS)
    assert told == [
        (
            "aide",
            "Asks with no note or state change for 3 days:\n"
            "- #1 alex, open, 4d: ship the export\n"
            "- #2 boris, in progress, 3d: fix login\n"
            "- waiting on the owner (1): #3 alex",
        )
    ]
    assert run(conn, config, 4 * DAY_MS + HOUR_MS) == [], "one list a day"


def test_gates_and_asks_share_one_daily_message(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    add_stale_asks(conn)
    config = replace(CONFIG, review_gate_list=True, ask_stale_list=True)
    run(conn, config, 3 * DAY_MS)
    [(_, body)] = run(conn, config, 4 * DAY_MS)
    assert body.startswith("PRs ready on GitHub but held out of the owner's review order for over 24 h:\n- ")
    assert "\nAsks with no note or state change for 3 days:\n- #1 alex" in body


def test_a_long_section_cannot_hide_the_others_and_each_says_where_the_rest_are(tmp_path: Path) -> None:
    conn = setup_red_pr(tmp_path)
    config = replace(CONFIG, review_gate_list=True, ask_stale_list=True)
    prs = [
        make_pr(ref=f"pr:Org/app#{n}", number=n, url=f"https://x/{n}", checks="FAILURE", bot_cleared=True)
        for n in range(10, 80)
    ]
    with transaction(conn):
        store_open_prs(conn, prs, 900)
        for n in range(60):
            add_ask(conn, "alex", "aide", f"words {n}", "tab", [], 0)
        conn.execute("UPDATE asks SET wait_on = 'release' WHERE id > 10")
    run(conn, config, 1000)
    [(_, body)] = run(conn, config, 1000 + 4 * DAY_MS)
    assert len(body) <= 2000
    assert "more: guild review list shows every one\nAsks with no note or state change for 3 days:\n- #1 alex" in body
    assert "\n- waiting on release (50): #11 alex" in body and "\n- waiting on release (50): #31 alex" in body


def test_a_page_link_cut_in_an_asks_words_does_not_stop_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unready(_conn: Any, text: str) -> list[str]:
        return [slug for slug in re.findall(r"/p/([\w-]+)", text) if slug != "export-dashboard"]

    monkeypatch.setattr(pages, "find_unready_citations", unready)
    monkeypatch.setattr(asks, "find_unready_citations", unready)
    conn = setup_pr(tmp_path)
    words = "Please finish the export settings, then check every one of the screens in /p/export-dashboard"
    with transaction(conn):
        add_session(conn, "c-aide", "aide")
        add_ask(conn, "alex", "aide", words, "tab", [], 0)
    [(_, body)] = run(conn, replace(CONFIG, ask_stale_list=True), 4 * DAY_MS)
    assert body.endswith("in (page ex, no local file)…")


def test_asks_of_a_locked_tab_stay_off_the_daily_list(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    with transaction(conn):
        add_session(conn, "c-aide", "aide")
        add_session(conn, "c-alex", "alex")
        conn.execute("UPDATE surfaces SET workspace_name = '🔒 Private' WHERE handle = 'alex'")
        add_ask(conn, "alex", "aide", "private plans", "tab", [], 0)
        add_ask(conn, "kim", "aide", "open plans", "tab", [], 0)
    [(_, body)] = run(conn, replace(CONFIG, ask_stale_list=True), 4 * DAY_MS)
    assert "open plans" in body and "private plans" not in body


def run_aged_drafts(conn: Any, now: int, config: Any = CONFIG) -> list[tuple[str, str]]:
    with transaction(conn):
        sent = tell_aged_drafts(conn, config, now)
    return [
        (recipient.handle, str(conn.execute("SELECT body FROM messages WHERE id = ?", (message_id,)).fetchone()[0]))
        for message_id, recipient in sent
    ]


def test_a_draft_open_over_14_days_is_told_to_its_lead_then_again_after_7_days(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, draft=True, created_at=iso(1000))
    with transaction(conn):
        add_lead(conn, "Alex", "s-alex")
        add_session(conn, "c-lead", "alex", surface="s-alex", session="tab-alex")
        add_session(conn, "c1", "worker", branch="dev/x", session="tab-worker")
        conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('tab-worker', 'tab-alex')")
    at_14_days = run_aged_drafts(conn, 1000 + 14 * DAY_MS)
    first = run_aged_drafts(conn, 1000 + 15 * DAY_MS)
    day_6 = run_aged_drafts(conn, 1000 + 22 * DAY_MS - 1)
    day_7 = run_aged_drafts(conn, 1000 + 22 * DAY_MS)
    assert at_14_days == [] and day_6 == []
    assert first == [
        (
            "alex",
            "These drafts have been open for more than 14 days and name nothing they wait for. For each: mark it "
            "ready for review (gh pr ready <url>), name what it waits for in its body ('Merge after #N'), or close it. "
            "bridge asks again in 7 days while it stays:\n"
            "- https://github.com/Org/app/pull/7 (T): open 15 days",
        )
    ]
    assert [(handle, body.rsplit(": ", 1)[1]) for handle, body in day_7] == [("alex", "open 22 days")]


@pytest.mark.parametrize(
    "changes",
    [
        {"draft": False},
        {"preconditions": ('its body says: "Merge after the API is out"',)},
        {"must_merge": ("Org/app#5",)},
        {"base": "release/1"},
    ],
    ids=["ready", "names-what-it-waits-for", "names-an-open-pr", "backport"],
)
def test_no_draft_age_notice_for_a_ready_pr_a_named_dependency_or_a_backport(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    config = replace(CONFIG, backport_bases=("release/*",))
    conn = setup_pr(tmp_path, **{"draft": True, "created_at": iso(1000), **changes})
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        pr = make_pr(**{"draft": True, "created_at": iso(1000), **changes})
        store_dependencies(conn, map_prs_to_dependencies([pr], {"Org/app#5": "OPEN"}, config.backport_bases))
    assert run_aged_drafts(conn, 30 * DAY_MS, config) == []


@pytest.mark.parametrize(
    ("changes", "days"),
    [
        ({"draft": True, "created_at": iso(1000)}, 20),
        # Not read from GitHub yet: counted from when the queue first saw it.
        ({"draft": True}, 0),
        ({"draft": False, "created_at": iso(1000)}, None),
    ],
    ids=["from-creation", "from-first-seen", "ready"],
)
def test_the_queue_counts_the_days_a_draft_has_been_open(
    tmp_path: Path, changes: dict[str, Any], days: int | None
) -> None:
    conn = setup_pr(tmp_path, **changes)
    conn.execute("UPDATE review_prs SET first_seen_at = ?", (20 * DAY_MS,))
    view: Any = map_db_to_reviews(conn, CONFIG, 1000 + 20 * DAY_MS)
    assert view["prs"][0]["draft_days"] == days


def setup_pr_lacking_lines(tmp_path: Path, owner: str = "worker") -> Any:
    conn = setup_pr(tmp_path, bot_cleared=True)
    with transaction(conn):
        add_lead(conn, "Alex", "s-alex")
        add_session(
            conn, "c-lead", "alex", surface="s-alex", session="tab-alex", branch="dev/x" if owner == "lead" else "other"
        )
        if owner == "worker":
            add_session(conn, "c1", "worker", branch="dev/x", session="tab-worker")
            conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('tab-worker', 'tab-alex')")
    return conn


def set_usage_missing(conn: Any, words: str | None = "off by default") -> None:
    with transaction(conn):
        conn.execute("UPDATE review_prs SET usage_missing = ?", (words,))


def test_a_pr_lacking_only_a_line_is_told_every_2_h_and_to_the_lead_once_after_4_h(tmp_path: Path) -> None:
    conn = setup_pr_lacking_lines(tmp_path)
    set_usage_missing(conn)
    config = replace(CONFIG, review_gate_reminders=True)
    times = [0, 2 * HOUR_MS - 1, 2 * HOUR_MS, 3 * HOUR_MS, 4 * HOUR_MS, 6 * HOUR_MS, 8 * HOUR_MS]
    told = {at: run(conn, config, 1000 + at) for at in times}
    assert {at: [handle for handle, _ in sent] for at, sent in told.items()} == {
        0: [],
        2 * HOUR_MS - 1: [],
        2 * HOUR_MS: ["worker"],
        3 * HOUR_MS: [],
        4 * HOUR_MS: ["worker", "alex"],
        6 * HOUR_MS: ["worker"],
        8 * HOUR_MS: ["worker"],
    }
    [(_, to_owner), (_, to_lead)] = told[4 * HOUR_MS]
    assert "only thing missing" in to_owner and "add a section headed '## How this will be used'" in to_owner
    assert to_lead.endswith("add a section headed '## How this will be used'; owner worker")


def test_the_missing_related_line_is_given_with_its_number(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        prs = [
            make_pr(bot_cleared=True, files=("a.py",)),
            make_pr(
                ref="pr:Org/app#8",
                number=8,
                head="dev/y",
                head_oid="b1",
                commits=(("b1", 1000),),
                bot_cleared=True,
                files=("a.py",),
            ),
        ]
        store_open_prs(conn, prs, 900)
        add_session(conn, "c2", "other", branch="dev/y", surface="s2", session="tab-2")
    config = replace(CONFIG, review_gate_reminders=True)
    run(conn, config, 1000)
    [(handle, body)] = run(conn, config, 1000 + 2 * HOUR_MS)
    assert handle == "other"
    assert "add 'Related: #7 — independent because …' (or 'Related: #7 — stacked …')" in body


def test_a_lead_that_owns_the_pr_gets_one_message(tmp_path: Path) -> None:
    conn = setup_pr_lacking_lines(tmp_path, owner="lead")
    set_usage_missing(conn)
    config = replace(CONFIG, review_gate_reminders=True)
    run(conn, config, 1000)
    assert [handle for handle, _ in run(conn, config, 1000 + 4 * HOUR_MS)] == ["alex"]


def test_another_gate_keeps_the_slow_reminder_and_the_2_h_start_when_it_clears(tmp_path: Path) -> None:
    conn = setup_pr_lacking_lines(tmp_path)
    set_usage_missing(conn)
    config = replace(CONFIG, review_gate_reminders=True)
    red = {"checks": "FAILURE", "bot_cleared": True}
    with transaction(conn):
        store_open_prs(conn, [make_pr(**red)], 900)
    set_usage_missing(conn)
    run(conn, config, 1000)
    assert run(conn, config, 1000 + 2 * HOUR_MS) == []
    assert [handle for handle, _ in run(conn, config, 1000 + 4 * HOUR_MS)] == ["worker"]
    with transaction(conn):
        store_open_prs(conn, [make_pr(bot_cleared=True)], 1000 + 20 * HOUR_MS)
    set_usage_missing(conn)
    assert run(conn, config, 1000 + 20 * HOUR_MS) == []
    assert [handle for handle, _ in run(conn, config, 1000 + 22 * HOUR_MS)] == ["worker"]
    set_usage_missing(conn, None)
    assert run(conn, config, 1000 + 30 * HOUR_MS) == []
    assert conn.execute("SELECT count(*) FROM signal_posts WHERE key LIKE 'gate-%'").fetchone()[0] == 0
