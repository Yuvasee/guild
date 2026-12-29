import argparse
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_page_input_errors import DOM, PAGE
from test_review_worktree import NOW, REF, TOP, large
from test_reviews import setup_pr

from bridge.cli_guild import cmd_review_doc
from bridge.config import Config, map_toml_to_config
from bridge.db import transaction
from bridge.review_doc_check import has_embedded_video
from bridge.review_notices import list_gates
from bridge.review_queue import DRAFTS, PUBLISHED, VIDEO_GAP, WAITING_FOR_YOU, map_db_to_reviews
from bridge.review_worktree import DocError, register_doc

VIDEO = '<figure><video controls src="data:video/mp4;base64,AAAA"></video></figure>'
SINCE = NOW


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    return setup_pr(tmp_path, **large())


def config_with(since: int | None = SINCE) -> Config:
    return Config(review_org="Org", review_author="me", review_doc_video_since=since)


def register(conn: sqlite3.Connection, tmp_path: Path, html: str, now: int = NOW, reason: str | None = None) -> None:
    source = tmp_path / "doc.html"
    source.write_text(html)
    with transaction(conn):
        register_doc(conn, config_with(), REF, source, now, reason)


def view(conn: sqlite3.Connection, config: Config | None = None) -> dict[str, Any]:
    reviews: Any = map_db_to_reviews(conn, config or config_with(), NOW)
    return reviews["prs"][0]


def gates(conn: sqlite3.Connection) -> list[str]:
    return list_gates(conn, config_with(), conn.execute("SELECT * FROM review_prs").fetchone(), {})


def test_a_doc_without_a_video_keeps_its_pr_out_of_the_owners_list_until_it_has_one(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    register(conn, tmp_path, TOP)
    pr = view(conn)
    assert (pr["group"], pr["reviews_gap"], pr["holds"]) == (DRAFTS, VIDEO_GAP, ["doc has no video"])
    assert gates(conn) == [VIDEO_GAP], "its lead is reminded of it as of any gate"
    register(conn, tmp_path, TOP + VIDEO, NOW + 1)
    pr = view(conn)
    assert (pr["group"], pr["reviews_gap"]) == (WAITING_FOR_YOU, None) and gates(conn) == []


def test_a_reason_for_no_video_makes_the_pr_ready_and_stays_until_a_video_comes(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    register(conn, tmp_path, TOP, reason=" a private\n doc ")
    register(conn, tmp_path, TOP, NOW + 1)
    pr = view(conn)
    assert (pr["group"], pr["doc_no_video"]) == (WAITING_FOR_YOU, "a private doc")
    register(conn, tmp_path, TOP + VIDEO, NOW + 2)
    assert view(conn)["doc_no_video"] is None
    register(conn, tmp_path, TOP, NOW + 3)
    assert view(conn)["reviews_gap"] == VIDEO_GAP


def test_an_empty_reason_or_one_beside_a_video_is_refused(conn: sqlite3.Connection, tmp_path: Path) -> None:
    with pytest.raises(DocError, match="needs a reason"):
        register(conn, tmp_path, TOP, reason=" ")
    with pytest.raises(DocError, match="has a video"):
        register(conn, tmp_path, TOP + VIDEO, reason="private")
    assert not view(conn)["has_doc"]


def test_a_pr_waiting_before_the_settings_time_stays_also_when_its_doc_is_registered_again(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    register(conn, tmp_path, TOP, SINCE - 1)
    register(conn, tmp_path, TOP, SINCE + 1)
    pr = view(conn)
    assert (pr["group"], pr["reviews_gap"]) == (WAITING_FOR_YOU, None)


def test_a_published_pr_a_pr_with_no_doc_and_the_setting_off_change_nothing(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    with transaction(conn):
        conn.execute("UPDATE review_prs SET loc = 40")
    assert view(conn)["group"] == WAITING_FOR_YOU
    register(conn, tmp_path, TOP, reason="private")
    off = view(conn, config_with(None))
    assert (off["group"], off["reviews_gap"], off["doc_no_video"]) == (WAITING_FOR_YOU, None, None)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET doc_no_video_reason = NULL")
    assert view(conn, config_with(None))["group"] == WAITING_FOR_YOU
    assert view(conn)["group"] == DRAFTS
    with transaction(conn):
        conn.execute("UPDATE review_prs SET reviewed_at = 1")
    pr = view(conn)
    assert (pr["group"], pr["reviews_gap"]) == (PUBLISHED, None)


def test_a_draft_hears_of_the_missing_video_too(conn: sqlite3.Connection, tmp_path: Path) -> None:
    with transaction(conn):
        conn.execute("UPDATE review_prs SET draft = 1")
    register(conn, tmp_path, TOP)
    pr = view(conn)
    assert (pr["reviews_gap"], pr["holds"]) == (VIDEO_GAP, ["draft"])


@pytest.mark.parametrize(
    ("html", "found"),
    [
        (VIDEO, True),
        ('<video><source src="data:video/webm;base64,AA" type="video/webm"></video>', True),
        ("<video controls></video>", False),
        ('<video src="clip.mp4"></video>', False),
        ('<video src="https://x.test/clip.mp4"></video>', False),
        (f"<!-- {VIDEO} --><script>const v = '{VIDEO}'</script>", False),
        ('<audio><source src="data:video/mp4;base64,AA"></audio>', False),
    ],
)
def test_only_a_video_whose_source_is_in_the_page_counts(html: str, found: bool) -> None:
    assert has_embedded_video(html) is found


def test_the_setting_is_a_time_with_its_zone() -> None:
    assert map_toml_to_config({}).review_doc_video_since is None
    config = map_toml_to_config({"review_doc_video_since": "2026-01-31T09:00:00Z"})
    assert config.review_doc_video_since == 1_769_850_000_000
    for value in ("2026-01-31T09:00:00", "yes"):
        with pytest.raises(ValueError, match="review_doc_video_since"):
            map_toml_to_config({"review_doc_video_since": value})


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_owner_sees_the_reason_on_the_prs_row(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(
        DOM
        + script.group(1)
        + """
state.now = 1000;
state.reviews = { prs: [] };
const row = renderQueueTableRow({ ref: "o/r#1", label: "r#1", url: "u", title: "T", group: "waiting", draft: false,
  holds: [], held_since: 0, waiting_days: null, first_seen_at: 0, draft_days: null, group_why: "", repo: "o/r",
  number: 1, restricted: [], approvers: [], resolve_threads: [], loc: 5, lead: "x", owner: "x",
  doc_no_video: "a private doc" });
const marks = row.children.find((n) => n.classList.contains("pr")).children.filter((n) => n.className === "mark");
console.log(marks.map((n) => n.textContent).join("|"));
"""
    )
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "no video: a private doc"


def test_registering_without_a_video_tells_the_lead_and_still_registers(
    conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "doc.html"
    source.write_text(TOP)
    args = argparse.Namespace(pr="Org/app#7", file=str(source), no_video=None)
    assert cmd_review_doc(args, conn, config_with()) == 0
    shown = capsys.readouterr()
    assert "document registered" in shown.out and VIDEO_GAP in shown.err and "--no-video" in shown.err
