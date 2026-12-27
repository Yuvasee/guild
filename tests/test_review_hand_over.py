import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_page_input_errors import DOM, PAGE
from test_reviews import CONFIG, REF, comment, make_pr, setup_pr

from bridge.board import Recipient
from bridge.db import transaction
from bridge.guard import HANDED_OVER, Target, find_merge_blocks, map_merge_blocks_to_lines
from bridge.review_classify import store_comments
from bridge.review_hand_over import (
    clear_hand_over,
    map_db_to_handed_over,
    record_hand_over,
    tell_quiet_hand_overs,
)
from bridge.review_post import ask_to_clean_up
from bridge.review_queue import MS_PER_DAY, map_db_to_reviews
from bridge.reviews import list_missing_refs, mark_closed, store_open_prs


def add_decision(conn: Any, answer: str | None) -> int:
    cursor = conn.execute(
        "INSERT INTO user_items (created_at, severity, text, source, kind, answer) "
        "VALUES (1, 'action', 't', 'agent', 'decision', ?)",
        (answer,),
    )
    return int(cursor.lastrowid)


def hand_over(conn: Any) -> None:
    with transaction(conn):
        record_hand_over(conn, REF, "Mira", add_decision(conn, "Give it to Mira"), "eli", 2000)


def list_queue_refs(conn: Any) -> list[str]:
    return [pr["ref"] for pr in map_db_to_reviews(conn, CONFIG, 3000)["prs"]]  # type: ignore[attr-defined]


def test_a_handed_over_pr_is_listed_apart_until_it_closes_on_github(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    hand_over(conn)
    with transaction(conn):
        store_open_prs(conn, [make_pr(head_oid="b2", updated_at="2026-11-03T10:00:00Z")], 2500)
        assert ask_to_clean_up(conn, CONFIG, 2600) == []
    assert list_queue_refs(conn) == []
    [shown] = map_db_to_handed_over(conn, CONFIG, 2000 + 3 * MS_PER_DAY)
    assert (shown["label"], shown["to"], shown["days_quiet"]) == ("app#7", "Mira", 3)

    assert list_missing_refs(conn, []) == [REF]
    with transaction(conn):
        mark_closed(conn, [REF], 9000)
    assert map_db_to_handed_over(conn, CONFIG, 9000) == [] and list_queue_refs(conn) == []


def test_taken_back_it_is_in_the_queue_at_once_and_nobody_hears_it_closed(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    hand_over(conn)
    with transaction(conn):
        clear_hand_over(conn, REF)
        assert ask_to_clean_up(conn, CONFIG, 2600) == []
    assert list_queue_refs(conn) == [REF] and map_db_to_handed_over(conn, CONFIG, 3000) == []


def test_the_assistant_hears_once_per_14_days_without_a_persons_commit_review_or_comment(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    hand_over(conn)
    sent: list[str] = []

    def send(conn: Any, handle: str, text: str, now: int) -> tuple[int, Recipient]:
        sent.append(f"{handle}: {text}")
        return len(sent), mock.Mock(spec=Recipient)

    def poll(now: int, *comments: Any) -> None:
        with transaction(conn), mock.patch("bridge.review_hand_over.send_to_handle", send):
            store_open_prs(conn, [make_pr()], now)
            store_comments(conn, CONFIG, REF, "2026-11-02T10:00:00Z", list(comments), 2_000_000_000_000)
            tell_quiet_hand_overs(conn, CONFIG, now)

    start, day = 2000, MS_PER_DAY
    poll(start + 14 * day - 1)
    assert sent == []
    bot = comment("i1", at=start + 5 * day, body="Must fix", author="bot")
    ours = comment("i2", at=start + 6 * day, body="🤖 Claude: Fixed.")
    poll(start + 14 * day, bot, ours)
    poll(start + 15 * day)
    assert len(sent) == 1 and sent[0].startswith(f"{CONFIG.assistant_handle}: https://github.com/Org/app/pull/7")

    poll(start + 16 * day, comment("i3", at=start + 16 * day, body="On it", author="mira"))
    poll(start + 29 * day)
    assert len(sent) == 1
    poll(start + 30 * day)
    assert len(sent) == 2


def test_with_no_live_assistant_the_poll_goes_on_and_tells_later(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    hand_over(conn)
    now = 2000 + 14 * MS_PER_DAY
    with transaction(conn):
        store_open_prs(conn, [make_pr()], now)
        conn.execute("UPDATE review_prs SET comments_read_for = updated_at")
        assert tell_quiet_hand_overs(conn, CONFIG, now) == []
    assert conn.execute("SELECT count(*) FROM signal_posts").fetchone()[0] == 0


@pytest.mark.parametrize("key", [REF.lower(), "branch:org/app:dev/x"])
def test_its_merge_is_refused_even_approved_and_green(tmp_path: Path, key: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hand_over(conn)
    with mock.patch("bridge.review_github.fetch_merge_facts") as fetch:
        [refused] = find_merge_blocks(conn, CONFIG, [Target(key, "gh pr merge")], 1000)
    fetch.assert_not_called()
    assert refused.waits == (HANDED_OVER,)
    assert "handed over to Mira, who merges it" in map_merge_blocks_to_lines([refused], "Theo", "Theo")[0]


def test_a_hand_over_needs_the_owners_answer_and_an_open_pr(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    with pytest.raises(ValueError, match="the owner answered"), transaction(conn):
        record_hand_over(conn, REF, "Mira", add_decision(conn, None), "eli", 1000)
    assert list_queue_refs(conn) == [REF]
    hand_over(conn)
    with pytest.raises(ValueError, match="not an open PR"):
        hand_over(conn)
    with pytest.raises(ValueError, match="is not handed over"), transaction(conn):
        clear_hand_over(conn, "pr:Org/app#8")


@pytest.mark.skipif(shutil.which("node") is None, reason="node runs the page's own script")
def test_the_page_lists_it_under_its_own_header_with_the_person_and_the_days(tmp_path: Path) -> None:
    script = PAGE.read_text().split("<script>")[-1].split("</script>")[0]
    pr = {"label": "app#7", "url": "u", "title": "T", "to": "Mira", "at": 1, "decision": 5, "days_quiet": 3}
    checks = f"""
const body = renderHandedOver([{json.dumps(pr)}]);
const words = (n) => (n.textContent || "") + (n.text || "") + (n.children || []).map(words).join("|");
const all = words(body);
for (const part of ["Handed over", "app#7", "Mira", "last update 3 days ago"])
  if (!all.includes(part)) throw new Error(part + " not in " + all);
"""
    path = tmp_path / "guild.js"
    path.write_text(DOM + script + checks)
    result = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-800:]
