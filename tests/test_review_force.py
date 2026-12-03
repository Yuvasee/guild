import argparse
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_leads import Team
from test_reviews import CONFIG, REF, ready_view, setup_pr

from bridge.auto_merge import map_row_to_auto_merge_block, merge_pr
from bridge.board import Party
from bridge.cli_guild import cmd_review_force_approve
from bridge.config import Config
from bridge.db import transaction
from bridge.errors import UsageError
from bridge.guard import map_row_to_merge_facts
from bridge.review_merge import map_row_to_approval_words

FORCE = replace(CONFIG, assistant_handle="aide", owner_name="Theo", review_bot_ssh="bot-host")
WORDS = 'ship it, "now" $(rm -rf /)'
ORDER = argparse.Namespace(pr="Org/app#7", owner_said=WORDS)
URL = "https://github.com/Org/app/pull/7#pullrequestreview-1"


def run_command(
    conn: Any, handle: str = "aide", args: argparse.Namespace = ORDER, config: Config = FORCE,
    posted: Any = None, heads: tuple[str, str] = ("a1", "a1"),
) -> mock.MagicMock:  # fmt: skip
    answer = json.dumps({"html_url": URL, "user": {"login": "bot"}})
    done = posted if posted is not None else subprocess.CompletedProcess([], 0, answer, "")
    reads = [json.dumps({"state": "open", "head": {"sha": sha}}) for sha in heads]
    me = Party(conversation_id="c", handle=handle)
    with (
        mock.patch("bridge.cli_guild.current_party", return_value=me),
        mock.patch("bridge.review_force.run_gh", side_effect=reads),
        mock.patch("bridge.review_force.subprocess.run", side_effect=[done]) as ssh,
    ):
        cmd_review_force_approve(args, conn, config)
    return ssh


def read_row(conn: Any) -> Any:
    return conn.execute("SELECT * FROM review_prs WHERE ref = ?", (REF,)).fetchone()


@pytest.mark.parametrize(
    ("handle", "words", "config", "why"),
    [
        ("alex", WORDS, FORCE, "force-approve is aide's"),
        ("aide", "  ", FORCE, "needs Theo's own words"),
        ("aide", WORDS, replace(FORCE, review_bot_ssh=""), "set review_bot_ssh"),
    ],
)
def test_a_refused_force_approval_posts_and_records_nothing(
    tmp_path: Path, handle: str, words: str, config: Config, why: str
) -> None:
    conn = setup_pr(tmp_path)
    with mock.patch("bridge.review_force.subprocess.run") as ssh, pytest.raises(UsageError, match=why):
        run_command(conn, handle, argparse.Namespace(pr="Org/app#7", owner_said=words), config)
    assert not ssh.called and read_row(conn)["force_approved_at"] is None


def test_the_cli_refuses_a_lead_and_a_call_without_words(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    team.enroll()
    lead = team.guild("review", "force-approve", "acme/web#9", "--owner-said", "go", pid=team.a)
    wordless = team.guild("review", "force-approve", "acme/web#9", pid=team.a)
    assert lead.returncode == 2 and "force-approve is aide's" in lead.stderr
    assert wordless.returncode == 2 and "--owner-said" in wordless.stderr


def test_the_approval_is_posted_on_the_read_head_over_ssh_recorded_and_marked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = setup_pr(tmp_path, bot_approved=True, bot_cleared=True, approved_by=("mira",), merge_state="CLEAN")
    assert map_row_to_auto_merge_block(FORCE, read_row(conn), []) is None

    ssh = run_command(conn, heads=("a1", "b2"))

    command, sent = ssh.call_args.args[0], json.loads(ssh.call_args.kwargs["input"])
    assert command[-2:] == ["bot-host", "gh api --method POST repos/Org/app/pulls/7/reviews --input -"]
    assert (sent["commit_id"], sent["event"]) == ("a1", "APPROVE")
    assert sent["body"] == (
        "🤖 Claude: Approved on Theo's direct order. This is not a ReviewBot review: no code was reviewed for this "
        f'approval.\n\nTheo\'s words: "{WORDS}"\n\nApproved head: a1. This approval does not merge the PR.'
    )
    row = read_row(conn)
    assert (row["force_approved_by"], row["force_approved_oid"], row["force_approved_words"]) == ("aide", "a1", WORDS)
    assert row["force_approved_url"] == URL and row["force_approved_at"] and row["merge_ok_oid"] is None
    out = capsys.readouterr()
    assert URL in out.out and "the head moved to b2" in out.err
    view, _ = ready_view(conn)
    assert view["force_approved"] == "approved on the owner's order"
    assert view["force_approved_why"] == f'ReviewBot, head a1, no review: "{WORDS}"'
    assert "on Theo's order, not a review" in map_row_to_approval_words(row, FORCE)
    assert "without a review" in str(map_row_to_auto_merge_block(FORCE, row, []))
    alone = replace(FORCE, autonomy={"merge": "alone"})
    assert map_row_to_merge_facts(alone, row, None).merge_setting == "after-review"

    with transaction(conn):
        conn.execute("UPDATE review_prs SET head_oid = 'b2'")
    assert map_row_to_merge_facts(alone, read_row(conn), None).merge_setting == "after-review"
    assert map_row_to_auto_merge_block(FORCE, read_row(conn), []) is not None


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("ssh", 60), subprocess.CompletedProcess([], 1, "", "x")])
def test_a_post_with_no_confirmation_still_never_counts_as_a_review(tmp_path: Path, failure: Any) -> None:
    conn = setup_pr(tmp_path, bot_approved=True, bot_cleared=True, approved_by=("mira",), merge_state="CLEAN")
    with pytest.raises(UsageError, match="may or may not"):
        run_command(conn, posted=failure)
    row = read_row(conn)
    assert (row["force_approved_oid"], row["force_approved_url"]) == ("a1", None)
    assert map_row_to_auto_merge_block(FORCE, row, []) is not None
    assert ready_view(conn)[0]["force_approved"] == "the owner's order to approve not confirmed"


def test_an_order_recorded_while_the_automatic_merger_reads_github_stops_its_merge(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, bot_approved=True, bot_cleared=True, approved_by=("mira",), merge_state="CLEAN")
    row_read_before = read_row(conn)
    run_command(conn)
    with mock.patch("bridge.auto_merge.merge_on_github") as merge:
        assert merge_pr(conn, FORCE, row_read_before, 2000) == []
    assert not merge.called


def test_a_pr_with_github_auto_merge_on_is_not_approved(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    armed = json.dumps({"state": "open", "head": {"sha": "a1"}, "auto_merge": {"merge_method": "squash"}})
    me = Party(conversation_id="c", handle="aide")
    with (
        mock.patch("bridge.cli_guild.current_party", return_value=me),
        mock.patch("bridge.review_force.run_gh", return_value=armed),
        mock.patch("bridge.review_force.subprocess.run") as ssh,
        pytest.raises(UsageError, match="auto-merge on"),
    ):
        cmd_review_force_approve(ORDER, conn, FORCE)
    assert not ssh.called and read_row(conn)["force_approved_at"] is None


def test_a_pr_outside_the_queue_is_refused(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET closed_at = 600")
    with pytest.raises(UsageError, match="not an open PR"):
        run_command(conn)
