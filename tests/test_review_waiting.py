import argparse
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_reviews import CONFIG, comment, make_pr, store

from bridge.cli_guild import cmd_day
from bridge.db import connect, transaction
from bridge.review_classify import HIS
from bridge.reviews import store_open_prs

NOW = int(datetime.fromisoformat("2026-11-23T09:00:00+00:00").timestamp() * 1000)
DAY = 86_400_000


def add_pr(conn: Any, number: int, days_ago: int, **changes: Any) -> None:
    values: dict[str, Any] = {
        "ref": f"pr:Org/app#{number}",
        "number": number,
        "title": f"Change {number}",
        "url": f"https://github.com/Org/app/pull/{number}",
        "head": f"dev/{number}",
        "head_oid": f"a{number}",
    }
    pr = make_pr(**{**values, **changes})
    with transaction(conn):
        store_open_prs(conn, [pr], NOW - days_ago * DAY)


def run_day(conn: Any, capsys: pytest.CaptureFixture[str], now: int) -> list[str]:
    with (
        mock.patch("bridge.cli_guild.now_ms", return_value=now),
        mock.patch("bridge.cli_guild.read_tree", return_value=None),
        mock.patch("bridge.cli_guild.assess_leads", return_value=[]),
    ):
        assert cmd_day(argparse.Namespace(), conn, CONFIG) == 0
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("Longest waiting")]


def line(number: int, days: int, waits_on: str = f"waits for {CONFIG.owner_name}") -> str:
    return (
        f'Longest waiting: app#{number} "Change {number}", {waits_on}, {days} days: '
        f"https://github.com/Org/app/pull/{number}"
    )


def publish(conn: Any, number: int, days_ago: int) -> None:
    with transaction(conn):
        conn.execute("UPDATE review_prs SET reviewed_at = ? WHERE number = ?", (NOW - days_ago * DAY, number))


def test_the_day_report_names_the_longest_waiting_pr_and_rotates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "t.db")
    add_pr(conn, 1, 30, draft=True)
    add_pr(conn, 2, 25, title="Do not merge: spike")
    add_pr(conn, 3, 20)
    add_pr(conn, 4, 10)
    add_pr(conn, 5, 7)

    assert run_day(conn, capsys, NOW) == [line(3, 20)]
    assert run_day(conn, capsys, NOW + 3_600_000) == [line(3, 20)], "a second run that day keeps it"
    assert run_day(conn, capsys, NOW + DAY) == [line(4, 11)], "the oldest was shown; the next one that is due"
    assert run_day(conn, capsys, NOW + 2 * DAY) == [line(5, 9)]
    assert run_day(conn, capsys, NOW + 3 * DAY) == []
    assert run_day(conn, capsys, NOW + 7 * DAY) == [line(3, 27)]


def test_a_pr_back_after_the_owners_comments_counts_from_the_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "t.db")
    add_pr(conn, 7, 30, commits=(("a7", NOW - 30 * DAY),))
    store(conn, comment(at=NOW - 20 * DAY))
    with transaction(conn):
        conn.execute("UPDATE review_comments SET verdict = ?", (HIS,))
    assert run_day(conn, capsys, NOW) == [], "his comments are open: it waits on its owner, not on him"

    add_pr(conn, 7, 0, commits=(("a7", NOW - 30 * DAY), ("b7", NOW - 9 * DAY)))
    assert run_day(conn, capsys, NOW) == [line(7, 9)]


def test_a_published_pr_still_open_is_named_by_its_days_since_publishing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "t.db")
    add_pr(conn, 1, 40)
    publish(conn, 1, 2)
    add_pr(conn, 2, 30)
    publish(conn, 2, 12)
    add_pr(conn, 3, 9)
    add_pr(conn, 4, 30, draft=True)
    publish(conn, 4, 20)
    add_pr(conn, 5, 30, title="Do not merge: spike")
    publish(conn, 5, 20)

    assert run_day(conn, capsys, NOW) == [line(2, 12, "published, not merged")]
    assert run_day(conn, capsys, NOW + DAY) == [line(3, 10)]
    assert run_day(conn, capsys, NOW + 2 * DAY) == []
    assert run_day(conn, capsys, NOW + 6 * DAY) == [line(1, 8, "published, not merged")]


@pytest.mark.parametrize("group_column", [None, "ready"])
def test_an_approved_clean_published_pr_is_named_as_approved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], group_column: str | None
) -> None:
    conn = connect(tmp_path / "t.db")
    add_pr(conn, 6, 30, approved_by=("kim",), merge_state="CLEAN")
    publish(conn, 6, 10)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET merge_path = ?", (group_column,))

    assert run_day(conn, capsys, NOW) == [line(6, 10, "approved, not merged")]


def test_a_published_pr_with_the_owners_comments_open_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "t.db")
    add_pr(conn, 8, 30, commits=(("a8", NOW - 30 * DAY),))
    publish(conn, 8, 20)
    store(conn, comment(at=NOW - 15 * DAY))
    with transaction(conn):
        conn.execute("UPDATE review_comments SET ref = 'pr:Org/app#8', verdict = ?", (HIS,))

    assert run_day(conn, capsys, NOW) == []


def test_a_post_found_late_counts_from_the_time_in_its_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    conn = connect(tmp_path / "t.db")
    add_pr(conn, 9, 30)
    link = f"https://x.slack.com/archives/C1/p{(NOW - 20 * DAY) // 1000}000000"
    with transaction(conn):
        conn.execute("UPDATE review_prs SET post_state = 'external', post_link = ?, post_at = ?", (link, NOW))

    assert run_day(conn, capsys, NOW) == [line(9, 20, "published, not merged")]
