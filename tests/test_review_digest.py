from dataclasses import replace
from pathlib import Path
from typing import Any

from test_reviews import CONFIG, add_answered_changes_request, make_pr, setup_pr

from bridge.db import transaction
from bridge.review_digest import build_digest
from bridge.review_post import record_post_choice
from bridge.reviews import store_open_prs

NOW = 2000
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


def test_a_pr_with_changes_requested_is_listed_and_says_so(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET changes_requested_by = '[\"kai\"]' WHERE number = 10")
    assert build_digest(conn, CONFIG_PEOPLE, NOW).splitlines()[-1] == (
        "<https://github.com/Org/app/pull/10|app#10> - Lonely - audience unknown - changes requested by kai"
    )


def test_with_review_digest_rereview_an_approved_pr_waiting_on_a_re_review_is_listed_and_names_who(
    tmp_path: Path,
) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET changes_requested_by = '[\"nina\"]' WHERE number IN (9, 10)")
        add_answered_changes_request(conn, "pr:Org/app#9", "nina", 1200, 1300)
        add_answered_changes_request(conn, "pr:Org/app#10", "nina", 1200, 1300)
    assert "app#9" not in build_digest(conn, CONFIG_PEOPLE, NOW), "off by default: an approved PR stays out"
    lines = build_digest(conn, replace(CONFIG_PEOPLE, review_digest_rereview=True), NOW).splitlines()
    assert lines[-2:] == [
        "<https://github.com/Org/app/pull/9|app#9> - Approved one - audience unknown - waiting on @nina to re-review",
        "<https://github.com/Org/app/pull/10|app#10> - Lonely - audience unknown - waiting on @nina to re-review",
    ]


def test_a_pr_the_review_bot_approved_at_its_head_is_left_out_and_one_it_approved_at_an_old_head_is_listed(
    tmp_path: Path,
) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Org/app#10", number=10, head_oid="new", bot_approved=True)], 600)
    assert "app#10" not in build_digest(conn, CONFIG_PEOPLE, NOW)
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Org/app#10", number=10, head_oid="newer", bot_approved=False)], 700)
    assert "app#10" in build_digest(conn, CONFIG_PEOPLE, NOW)


def test_a_pr_with_no_post_is_left_out_and_an_empty_digest_says_so(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET post_state = NULL WHERE number IN (7, 8, 10)")
    assert build_digest(conn, CONFIG_PEOPLE, NOW) == "Nothing waiting."


def test_a_stack_prints_parent_first_at_any_depth_in_one_group_whatever_its_issue_keys(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, number=20, ref="pr:Org/app#20", title="KEY-2 root", url="https://x/pull/20")
    with transaction(conn):
        for number, parent, seen in ((22, 21, 501), (21, 20, 502)):
            store_open_prs(
                conn,
                [
                    make_pr(
                        ref=f"pr:Org/app#{number}",
                        number=number,
                        title=f"KEY-{number} step",
                        url=f"https://x/pull/{number}",
                        stack_parent=f"pr:Org/app#{parent}",
                    )
                ],
                seen,
            )
        for number in (20, 21, 22):
            publish(conn, number)
    lines = build_digest(conn, CONFIG, NOW).splitlines()
    assert [line.split(" - ")[0] for line in lines] == [
        "*KEY-2*",
        "<https://x/pull/20|app#20>",
        "<https://x/pull/21|app#21>",
        "<https://x/pull/22|app#22>",
    ]
    assert "(on #21)" in lines[3]


def test_a_draft_is_left_out_and_a_title_cannot_become_slack_markup(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, title="Fix <T> & <!here>")
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Org/app#8", number=8, draft=True, url="https://x/pull/8")], 500)
        publish(conn, 7)
        publish(conn, 8)
    lines = build_digest(conn, CONFIG, NOW).splitlines()
    assert len(lines) == 2 and "Fix &lt;T&gt; &amp; &lt;!here&gt;" in lines[1] and "pull/8" not in lines[1]


def _store_chain(conn: Any, links: tuple[tuple[int, int | None], ...], **approved: tuple[str, ...]) -> None:
    with transaction(conn):
        for seen, (number, parent) in enumerate(links, 501):
            store_open_prs(
                conn,
                [
                    make_pr(
                        ref=f"pr:Org/app#{number}",
                        number=number,
                        title=f"KEY-{number} step",
                        url=f"https://x/pull/{number}",
                        stack_parent=f"pr:Org/app#{parent}" if parent else None,
                        approved_by=approved.get(str(number), ()),
                    )
                ],
                seen,
            )
            publish(conn, number)


def test_an_approved_middle_pr_does_not_cut_its_stack(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, number=20, ref="pr:Org/app#20", title="KEY-2 root", url="https://x/pull/20")
    _store_chain(conn, ((22, 21), (21, 20)), **{"21": ("kai",)})
    publish(conn, 20)
    lines = build_digest(conn, CONFIG, NOW).splitlines()
    assert [line.split(" - ")[0] for line in lines] == [
        "*KEY-2*",
        "<https://x/pull/20|app#20>",
        "<https://x/pull/22|app#22>",
    ]


def test_a_cycle_of_stack_parents_still_prints(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, number=7, ref="pr:Org/app#7", title="KEY-7 a", url="https://x/pull/7")
    with transaction(conn):
        conn.execute("UPDATE review_prs SET stack_parent = 'pr:Org/app#8' WHERE number = 7")
    _store_chain(conn, ((8, 7),))
    publish(conn, 7)
    lines = build_digest(conn, CONFIG, NOW).splitlines()
    assert sorted(line.split(" - ")[0] for line in lines[1:]) == [
        "<https://x/pull/7|app#7>",
        "<https://x/pull/8|app#8>",
    ]


def test_a_dismissed_request_for_changes_drops_its_mark(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, title="KEY-1 thing")
    publish(conn, 7)
    store_open_prs(conn, [make_pr(changes_requested_by=("kai",))], 500)
    assert "changes requested by kai" in build_digest(conn, CONFIG, NOW)
    store_open_prs(conn, [make_pr(changes_requested_by=())], 501)
    digest = build_digest(conn, CONFIG, NOW)
    assert "app#7" in digest and "changes requested" not in digest


def test_a_pr_waiting_over_a_week_starts_its_line_with_the_days_and_the_header_says_what_they_mean(
    tmp_path: Path,
) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute(
            "UPDATE review_prs SET post_state = 'posted', post_at = ? WHERE number = 10", (NOW - 8 * 86_400_000 - 5,)
        )
    lines = build_digest(conn, CONFIG_PEOPLE, NOW).splitlines()
    assert lines[0] == "⏳ N days = in the channel 7 days or more"
    assert [line for line in lines if line.startswith("⏳ *")] == [
        f"⏳ *8 days* <{URL[:-1]}10|app#10> - Lonely - audience unknown"
    ]


def test_a_pr_seen_long_ago_but_posted_recently_shows_no_days(tmp_path: Path) -> None:
    conn = seed(tmp_path)
    with transaction(conn):
        conn.execute(
            "UPDATE review_prs SET first_seen_at = ?, post_state = 'posted', post_at = ? WHERE number = 10",
            (NOW - 13 * 86_400_000, NOW - 2 * 86_400_000),
        )
    assert "⏳" not in build_digest(conn, CONFIG_PEOPLE, NOW)
