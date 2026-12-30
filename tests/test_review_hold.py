import json
import subprocess
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_leads import Team
from test_reviews import CONFIG, REF, add_session, comment, make_pr, ready_view, setup_pr, store

from bridge.attention import Project, map_page_to_ranked_page
from bridge.auto_merge import map_row_to_auto_merge_block
from bridge.config import Config
from bridge.db import connect, transaction
from bridge.gitinfo import RepoFacts
from bridge.guard import (
    HELD,
    READY,
    HostCheckout,
    HostRepoReader,
    Target,
    add_merge_base_targets,
    find_merge_blocks,
    make_host_repo_reader,
    map_command_to_targets,
    map_merge_blocks_to_lines,
)
from bridge.hooks import handle_pre_tool_use
from bridge.review_merge import MergeOkRefused, record_merge_ok, store_merge_blocks
from bridge.review_post import ReviewError, record_hold, record_publish, record_published_elsewhere, record_unhold
from bridge.review_queue import WAITING_FOR_YOU, map_db_to_reviews
from bridge.reviews import store_open_prs

OWNER = Config(review_org="Org", review_author="me", review_bot_logins=("bot",), owner_name="Theo")


def hold(conn: Any, ref: str = REF, why: str = "wants to read the migration first", now: int = 1500) -> None:
    with transaction(conn):
        record_hold(conn, CONFIG, ref, why, "eli", now)


def test_a_held_approved_green_pr_waits_for_the_owner_and_its_lead_hears_once_the_hold_ends(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
    assert ready_view(conn)[0]["approval_left"] == "ready: publish or press Merge"
    hold(conn)

    view, sent = ready_view(conn)
    assert view["merge_path"] is None and view["group"] == WAITING_FOR_YOU and sent == []
    assert view["approval_left"] == "held for your review" and view["can_publish"]
    assert view["held"] == "held for the owner" and view["held_why"] == "wants to read the migration first"
    store(conn, comment("p1", at=1400, body="An old remark"), comment("p2", at=1450, body="🤖 Claude: Fixed."))
    assert ready_view(conn)[0]["held"] is not None

    store(conn, comment("p3", at=2000, body="Looks right, merge it"), comment("p4", at=2200, body="🤖 Claude: Ok."))
    view, sent = ready_view(conn)
    assert view["held"] is None and view["merge_path"] is None
    assert view["approval_left"] == "ready: publish or press Merge"
    with transaction(conn):
        record_publish(conn, Config(), REF, "theo", 2200)
    view, sent = ready_view(conn)
    assert view["merge_path"] == READY and len(sent) == 1


@pytest.mark.parametrize(
    "why",
    [
        "Merge only after the release with #12",
        "waits until version 2.1 is live",
        "Merge after the 2.1 release",
        "не мерджим до выкатки",
        "Lands on Sunday 3 January",
        "Lands on January 3",
        "wait for release 1.15",
        "Waits for the next release",
        "ждём релиза",
        "держим до 3 января",
    ],
)
def test_a_hold_that_waits_for_a_release_or_a_date_must_say_what_breaks(tmp_path: Path, why: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    with pytest.raises(ReviewError, match="a release or a date holds no merge: merge it"):
        hold(conn, why=why)
    assert ready_view(conn)[0]["held"] is None

    with transaction(conn):
        record_hold(conn, CONFIG, REF, why, "eli", 1500, breaks="older readers reject the new field")
    assert ready_view(conn)[0]["held_why"] == f"{why} (merged now, it breaks: older readers reject the new field)"


@pytest.mark.parametrize(
    "why",
    [
        "Lands after #12, bottom up",
        "Main stands still until about 17:50, then it merges",
        "Merge after CI is green on the latest head",
        "Waits for Theo's decision",
        "ждём ответа дизайнера",
        "Theo decides first: it changes exports in the next release",
        "Merges together with #12, so no release ships keys that fail",
    ],
)
def test_a_hold_for_merge_order_a_check_or_a_question_needs_nothing_more(tmp_path: Path, why: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn, why=why)
    assert ready_view(conn)[0]["held_why"] == why


def test_the_owners_publish_after_a_hold_ends_it(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)
    with transaction(conn):
        record_publish(conn, Config(), REF, "theo", 1700)
    view, _ = ready_view(conn)
    assert view["held"] is None and view["group"] == READY


def test_a_post_in_the_channel_ends_no_hold_and_the_owners_comment_does(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)
    with transaction(conn):
        record_published_elsewhere(conn, Config(), REF, "https://x.slack.com/archives/C1/p1", 1600)
    view, _ = ready_view(conn)
    assert view["held"] is not None and view["group"] == "published", "anyone's post, found at any time later"
    store(conn, comment("p1", at=2000, body="Read it, fine"))
    assert ready_view(conn)[0]["held"] is None


@pytest.mark.parametrize("publish", ["page", "post"])
def test_a_published_pr_held_stays_held_on_every_merge_path_until_unheld(tmp_path: Path, publish: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",), bot_cleared=True)
    with transaction(conn):
        add_session(conn, "c1", "worker", branch="dev/x")
        if publish == "page":
            record_publish(conn, Config(), REF, "theo", 1400)
        else:
            record_published_elsewhere(conn, Config(), REF, "https://x.slack.com/archives/C1/p1", 1400)
    hold(conn)

    view, sent = ready_view(conn)
    assert view["held"] == "held for the owner" and view["merge_path"] is None and sent == []
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (REF,)).fetchone()
    assert map_row_to_auto_merge_block(CONFIG, row) == "held for the owner's review"
    assert view["can_ok_merge"] is False and view["merge_ok_needs"].startswith("held for your review (wants")
    with pytest.raises(MergeOkRefused, match="held for your review"), transaction(conn):
        record_merge_ok(conn, CONFIG, REF, "a1", "theo", 1700)
    with transaction(conn):
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
    targets = [Target(REF.lower(), "gh pr merge")]
    with mock.patch("bridge.review_github.fetch_merge_facts") as fetch:
        [refused] = find_merge_blocks(conn, CONFIG, targets, 1000)
    fetch.assert_not_called()
    assert refused.waits == (HELD,)

    with transaction(conn):
        record_unhold(conn, Config(), REF)
    view, sent = ready_view(conn)
    if publish == "page":
        assert view["held"] is None and view["merge_path"] == READY and len(sent) == 1
    else:
        assert view["held"] is None and view["approval_left"] == "ready: publish or press Merge", "a post is no word"


def test_a_published_pr_never_shows_as_waiting_even_with_a_stale_hold(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    hold(conn)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET post_state = 'external'")
    prs = cast(list[dict[str, Any]], map_db_to_reviews(conn, CONFIG, 2000)["prs"])
    assert prs[0]["group"] == "published"


def test_a_hold_needs_a_reason_an_open_pr_and_unhold_needs_a_hold(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, bot_approved=True)
    with pytest.raises(ReviewError, match="say why"):
        hold(conn, why="  ")
    with pytest.raises(ReviewError, match="not an open PR"):
        hold(conn, ref="pr:Org/app#8")
    (tmp_path / "d").mkdir()
    with pytest.raises(ReviewError, match="gh pr ready first"):
        hold(setup_pr(tmp_path / "d", draft=True))
    with pytest.raises(ReviewError, match="not held"), transaction(conn):
        record_unhold(conn, Config(), REF)
    hold(conn)
    hold(conn, why="second reason", now=9000)
    row = conn.execute("SELECT held_at, held_why FROM review_prs").fetchone()
    assert (row["held_at"], row["held_why"]) == (1500, "second reason")
    with transaction(conn):
        record_unhold(conn, Config(), REF)
    assert ready_view(conn)[0]["approval_left"] == "an approval", "the owner's word shows once the rest is done"


def test_the_merge_guard_refuses_a_held_pr_without_asking_github(tmp_path: Path) -> None:
    web = tmp_path / "web"
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Acme/Web#12", repo="Acme/Web", number=12, approved_by=("mira",))], 500)
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
    hold(conn, ref="pr:Acme/Web#12")
    targets = map_command_to_targets("gh pr merge https://github.com/Acme/Web/pull/12", str(web))

    with mock.patch("bridge.review_github.fetch_merge_facts") as fetch:
        [refused] = find_merge_blocks(conn, CONFIG, targets, 1000)
    fetch.assert_not_called()
    assert refused.waits == (HELD,)
    [line] = map_merge_blocks_to_lines([refused], "Theo", "Theo")
    assert "Acme/Web#12 is not mergeable yet: held for Theo's review (wants to read the migration first)" in line


def test_a_held_parent_rejoins_open_by_priority_and_its_dependent_follows_it(tmp_path: Path) -> None:
    code = make_pr(ref="pr:Org/mono#50", repo="Org/shop", number=50, title="PROJ-40 SSO", loc=50,
                   approved_by=("mira",))  # fmt: skip
    docs = make_pr(ref="pr:Org/docs#22", repo="Org/docs", number=22, loc=0, depends_on="Org/mono#50")
    other = make_pr(ref="pr:Org/mono#51", repo="Org/shop", number=51, loc=20)
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(conn, [code, docs, other], 500)
        store_merge_blocks(conn, Config())
    priority = [Project("sso", ("PROJ-40",))]

    def page() -> tuple[list[tuple[str, str]], list[str]]:
        shown: Any = map_page_to_ranked_page({"needs": []}, map_db_to_reviews(conn, OWNER, 2000), priority)
        return [(pr["ref"], pr["group"]) for pr in shown["reviews"]["prs"]], [
            item["key"] for item in shown["attention"]["ranking"]
        ]

    _, ranked = page()
    assert code.ref in ranked, "approved but not reviewed by the owner: it waits for them"
    hold(conn, ref=code.ref)
    rows, ranked = page()
    assert rows == [(code.ref, "waiting"), (docs.ref, "waiting"), (other.ref, "waiting")]
    assert ranked == [code.ref, docs.ref, other.ref]


def test_only_the_prs_lead_or_the_assistant_holds_it(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    team.enroll()
    ref = "pr:acme/web#9"
    with bridge_env.connect() as conn, transaction(conn):
        store_open_prs(conn, [make_pr(ref=ref, repo="acme/web", number=9, url="https://github.com/acme/web/pull/9")], 1)
    assert team.guild("work", "set", "Export worker", "acme/web#9", pid=team.a).returncode == 0

    stranger = team.guild("review", "hold", "acme/web#9", "the owner asked", pid=team.b)
    held = team.guild("review", "hold", "acme/web#9", "the owner asked", pid=team.a)
    listed = json.loads(team.guild("review", "list").stdout)["prs"][0]
    assert bridge_env.cli("handle", "aide", pid=team.b).returncode == 0
    unheld = team.guild("review", "unhold", "9", pid=team.b)

    assert stranger.returncode == 2 and "only the PR's lead or aide holds it; it is Alex's" in stranger.stderr
    assert held.returncode == 0, held.stderr
    assert listed["held"] == "held for the owner" and listed["held_by"] == "alex"
    assert unheld.returncode == 0, unheld.stderr


def _git_repo(path: Path, branch: str = "dev/x") -> Path:
    path.mkdir(parents=True)
    for args in (
        ["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
        ["remote", "add", "origin", "https://github.com/Org/app.git"], ["commit", "-q", "--allow-empty", "-m", "s"],
        ["switch", "-q", "-c", branch],
    ):  # fmt: skip
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)
    return path


def _verdict(conn: Any, command: str, cwd: Path | str, reader: HostRepoReader | None = None) -> str | None:
    payload: dict[str, object] = {
        "session_id": "c1", "cwd": str(cwd), "tool_name": "Bash", "tool_input": {"command": command},
    }  # fmt: skip
    out = handle_pre_tool_use(conn, payload, OWNER, reader)
    return json.loads(out)["hookSpecificOutput"].get("permissionDecisionReason") if out else None


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin dev/x",
        "git push --force-with-lease origin HEAD",
        "git push origin fix-local:dev/x",
        "git push origin +refs/heads/other:refs/heads/dev/x",
        "git push --all",
        "git push origin --delete dev/x",
        "gh pr update-branch 7",
        "gh pr update-branch",
        "gh api -X PUT repos/Org/app/pulls/7/update-branch",
        "gh api repos/Org/app/merges -f base=dev/x -f head=main",
        "gh api -X PATCH repos/Org/app/git/refs/heads/dev/x -f sha=abc -F force=true",
        "gh api -X PATCH repos/Org/app/git/refs/heads/dev/x --input body.json",
    ],
)
def test_a_write_to_a_held_prs_branch_is_refused_and_says_why_and_what_to_do(tmp_path: Path, command: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn, now=1_000)
    repo = _git_repo(tmp_path / "app")

    with mock.patch("bridge.hooks.time.time_ns", return_value=(1_000 + 3 * 3_600_000) * 1_000_000):
        reason = _verdict(conn, command, repo)

    assert reason is not None
    assert reason.startswith(
        "bridge: dev/x is the branch of Org/app#7, held for Theo's review by eli 3 h ago: wants to read the migration "
        "first. Nothing is pushed to it while Theo reads it"
    )
    assert "Keep the fix in a local commit or on a local branch" in reason
    assert "`guild review unhold Org/app#7`" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git push origin dev/y",
        "git push origin dev/x:dev/x-next",
        "git push --dry-run origin dev/x",
        "gh pr update-branch 8",
        "gh api repos/Org/app/merges -f base=dev/y -f head=main",
        "gh api repos/Org/app/git/refs/heads/dev/x",
    ],
)
def test_a_write_to_another_branch_or_a_read_of_the_held_one_passes(tmp_path: Path, command: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)

    assert _verdict(conn, command, _git_repo(tmp_path / "app")) is None


def _setup_two_prs(tmp_path: Path, **second: Any) -> Any:
    conn = connect(tmp_path / "t.db")
    other = make_pr(ref="pr:Org/app#8", number=8, url="https://github.com/Org/app/pull/8", **second)
    with transaction(conn):
        store_open_prs(conn, [make_pr(approved_by=("mira",)), other], 500)
    hold(conn)
    return conn


@pytest.mark.parametrize("command", ["gh pr merge 8", "gh pr merge dev/y"])
def test_merging_a_queued_pr_into_the_held_branch_is_refused(tmp_path: Path, command: str) -> None:
    conn = _setup_two_prs(tmp_path, head="dev/y", base="dev/x", approved_by=("mira",))

    reason = _verdict(conn, command, _git_repo(tmp_path / "app"))

    assert reason is not None and reason.startswith("bridge: dev/x is the branch of Org/app#7")


def test_merge_async_of_a_held_pr_is_refused_as_gh_pr_merge_is_and_an_unheld_one_passes(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    repo = _git_repo(tmp_path / "app")
    api = "gh api -X PUT repos/Org/app/pulls/7/merge-async -f sha=a1 -f merge_method=squash"
    plain = "gh pr merge 7 -R Org/app"
    unheld = (_verdict(conn, api, repo), _verdict(conn, plain, repo))
    hold(conn)

    held = _verdict(conn, api, repo)

    assert held is not None and held == _verdict(conn, plain, repo)
    assert unheld[0] == unheld[1] and not (unheld[0] or "").startswith("bridge: gh api"), unheld


def test_merging_a_pr_known_only_to_the_enrichment_cache_into_the_held_branch_is_refused(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)
    with transaction(conn):
        conn.execute(
            "INSERT INTO enrichment (ref, data, fetched_at) VALUES ('pr:Org/app#8', ?, 1)",
            (json.dumps({"base": "dev/x", "head": "dev/y", "state": "OPEN"}),),
        )

    repo = _git_repo(tmp_path / "app")

    reason = _verdict(conn, "gh pr merge 8", repo)
    targets = add_merge_base_targets(conn, map_command_to_targets("gh pr merge 8", str(repo)))

    assert reason is not None and reason.startswith("bridge: dev/x is the branch of Org/app#7")
    assert Target("branch:org/app:dev/x", "gh pr merge (base branch)") in targets


@pytest.mark.parametrize("command", ["gh pr update-branch 8", "gh api -X PUT repos/Org/app/pulls/8/update-branch"])
def test_updating_another_pr_that_shares_the_held_head_is_refused(tmp_path: Path, command: str) -> None:
    conn = _setup_two_prs(tmp_path, head="dev/x", base="release")

    reason = _verdict(conn, command, _git_repo(tmp_path / "app"))

    assert reason is not None and reason.startswith("bridge: dev/x is the branch of Org/app#7")


def test_closing_the_held_pr_with_its_branch_is_refused_and_closing_it_alone_is_not_this_rules_call(
    tmp_path: Path,
) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)
    repo = _git_repo(tmp_path / "app")

    deleted = _verdict(conn, "gh pr close 7 --delete-branch", repo)
    short = _verdict(conn, "gh pr close dev/x -d", repo)

    assert deleted is not None and "(gh pr close --delete-branch would change it)" in deleted
    assert short is not None
    assert _verdict(conn, "gh pr close 7", repo) is None


def test_a_ref_creation_before_a_merge_no_longer_hides_the_merge_from_the_guard(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)

    reason = _verdict(
        conn, "gh api -X POST repos/Org/app/git/refs -f ref=refs/heads/new -f sha=a1; gh pr merge 7 -R Org/app",
        _git_repo(tmp_path / "app"),
    )  # fmt: skip

    assert reason is not None and "Org/app#7 is not mergeable yet: held for Theo's review" in reason


def test_a_held_branch_is_open_to_pushes_again_once_unheld_or_once_the_owner_comments(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    repo = _git_repo(tmp_path / "app")
    hold(conn)
    with transaction(conn):
        record_unhold(conn, Config(), REF)
    assert _verdict(conn, "git push origin dev/x", repo) is None

    hold(conn, now=1_500)
    store(conn, comment("p1", at=1_400, body="An old remark"))
    ready_view(conn)
    assert _verdict(conn, "git push origin dev/x", repo) is not None

    store(conn, comment("p2", at=2_000, body="Rename the column first"))
    ready_view(conn)
    assert _verdict(conn, "git push origin dev/x", repo) is None


@pytest.mark.parametrize(
    "command",
    [
        "git push origin dev/x",
        "git push --force-with-lease",
        "gh api -X PUT repos/Org/app/pulls/7/update-branch",
        "gh api graphql -f query='mutation { updatePullRequestBranch(input: {pullRequestId: \"PR_1\"}) { x } }'",
    ],
)
def test_a_host_workers_write_to_a_held_branch_is_refused_the_same_way(tmp_path: Path, command: str) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    hold(conn)
    facts = RepoFacts("/home/dev/app", "dev/x", {"origin": "Org/app"})
    reader = make_host_repo_reader([HostCheckout("/home/dev/app", facts, facts.repo_root)], ("/home/dev",))

    reason = _verdict(conn, command, "/home/dev/app", reader)
    other = _verdict(conn, "git push origin dev/y", "/home/dev/app", reader)

    assert reason is not None and other is None
    if "graphql" not in command and "/update-branch" not in command:
        assert reason.startswith("bridge: dev/x is the branch of Org/app#7, held for Theo's review by eli")


def test_a_host_worker_updates_a_pr_that_is_not_held(tmp_path: Path) -> None:
    conn = _setup_two_prs(tmp_path, head="dev/y")
    facts = RepoFacts("/home/dev/app", "dev/y", {"origin": "Org/app"})
    reader = make_host_repo_reader([HostCheckout("/home/dev/app", facts, facts.repo_root)], ("/home/dev",))

    assert _verdict(conn, "gh pr update-branch 8", "/home/dev/app", reader) is None
    held = _verdict(conn, "gh pr update-branch 7", "/home/dev/app", reader)
    assert held is not None and held.startswith("bridge: dev/x is the branch of Org/app#7")


LINK = "https://x.slack.com/archives/C1/p1"
URL = "https://github.com/Org/app/pull/7"
OPTIONS = ["Publish", "Publish now", "Publish tomorrow", "Publish, but not yet", "Publisher first", "I look first"]


def add_card(conn: Any, answer: str | None = "Publish", at: int | None = 1700, **changes: Any) -> int:
    row = {
        "created_at": 1600, "severity": "action", "source": "agent", "kind": "decision", "text": "Publish it today?",
        "body": "10 lines, CI is green.", "links": json.dumps([{"label": "app#7", "url": URL}]),
        "options": json.dumps(OPTIONS), "answer": answer, "answered_at": at, "resolved_at": at, **changes,
    }  # fmt: skip
    names = ", ".join(row)
    with transaction(conn):
        cursor = conn.execute(
            f"INSERT INTO user_items ({names}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
        )
    return int(cursor.lastrowid)


def publish_by_decision(conn: Any, decision: int, config: Config = CONFIG) -> None:
    with transaction(conn):
        record_published_elsewhere(conn, config, REF, LINK, 9000, decision)


@pytest.mark.parametrize("posted_before", [False, True], ids=["first-record", "already-recorded"])
def test_the_owners_publish_answer_on_a_card_counts_as_their_publish(tmp_path: Path, posted_before: bool) -> None:
    conn = setup_pr(
        tmp_path, approved_by=("mira",), head_oid="a2", commits=(("a1", 1000), ("a2", 1800))
    )  # fmt: skip
    if posted_before:
        with transaction(conn):
            record_published_elsewhere(conn, CONFIG, REF, LINK, 1750)
        assert ready_view(conn)[0]["merge_path"] is None, "a post alone is no word of the owner's"
    hold(conn)
    publish_by_decision(conn, add_card(conn))
    row = conn.execute("SELECT * FROM review_prs").fetchone()
    assert (row["reviewed_at"], row["reviewed_oid"]) == (1700, "a1"), "as if pressed when they answered"
    assert (row["post_state"], row["post_link"], row["held_at"]) == ("external", LINK, None)
    view, _ = ready_view(conn)
    assert view["merge_path"] == READY and view["commits_since"] == 1


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"kind": "blocked"}, "not a decision card"),
        ({"answer": None, "at": None}, "no answer"),
        ({"answered_by": "xo"}, "relayed by xo"),
        ({"resolved_why": "withdrawn"}, "withdrawn"),
        ({"links": None}, "does not name"),
        ({"links": json.dumps([{"label": "PR", "url": "https://github.com/Org/lib/pull/7"}])}, "names another PR"),
        ({"body": "Goes out with #8."}, "names another PR"),
        ({"body": "Together: #7/#8."}, "names another PR"),
        ({"body": "Then PR 8."}, "names another PR"),
        ({"body": "Same as lib#7."}, "names another PR"),
        ({"body": "Together with pp#7."}, "names another PR"),
        ({"answer": "Publish app#8 now", "options": '["Publish app#8 now"]'}, "names another PR"),
        ({"options": '["Publish", "Publish #8"]'}, "names another PR"),
        ({"answer": "Publish it"}, "not one of the card's options"),
        ({"options": None}, "not one of the card's options"),
        ({"answer": "I look first"}, "does not say to publish"),
        ({"answer": "Publisher first"}, "does not say to publish"),
        ({"answer": "Publish tomorrow"}, "does not say to publish"),
        ({"answer": "Publish, but not yet"}, "does not say to publish"),
        ({"at": 1400}, "older than the hold"),
        ({"at": 900}, "no commit from before"),
    ],
)
def test_a_card_that_is_not_the_owners_publish_of_this_pr_records_nothing(
    tmp_path: Path, changes: dict[str, Any], why: str
) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    if changes.get("at") != 900:
        hold(conn)
    decision = add_card(conn, **changes)
    before = tuple(conn.execute("SELECT * FROM review_prs").fetchone())
    with pytest.raises(ReviewError, match=why):
        publish_by_decision(conn, decision)
    assert tuple(conn.execute("SELECT * FROM review_prs").fetchone()) == before


def test_a_card_may_name_the_pr_in_its_text_and_the_publish_word_is_configured(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    config = Config(publish_answer_words=("Ship",))
    options = json.dumps(["ship app#7 now", "Publish"])
    with pytest.raises(ReviewError, match="does not say to publish"):
        publish_by_decision(conn, add_card(conn, options=options), config)
    publish_by_decision(
        conn, add_card(conn, "ship app#7 now", text="PR #7 today?", links=None, options=options), config
    )
    assert conn.execute("SELECT reviewed_at FROM review_prs").fetchone()[0] == 1700


def test_a_repo_named_without_its_orgs_prefix_is_this_one_only_while_no_other_repo_fits(tmp_path: Path) -> None:
    pr = make_pr(ref="pr:Acme/acme-app#7", repo="Acme/acme-app", url="https://github.com/Acme/acme-app/pull/7")
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(conn, [pr], 500)
    decision = add_card(conn, text="Publish app#7?", links=json.dumps([{"label": "app#7", "url": pr.url}]))
    with transaction(conn):
        record_published_elsewhere(conn, CONFIG, pr.ref, LINK, 9000, decision)
        conn.execute("UPDATE review_prs SET reviewed_at = NULL")
        store_open_prs(conn, [pr, make_pr()], 500)
    with pytest.raises(ReviewError, match="names another PR"), transaction(conn):
        record_published_elsewhere(conn, CONFIG, pr.ref, LINK, 9000, decision)


def test_a_newer_publish_answer_ends_a_hold_put_on_an_already_published_pr(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, approved_by=("mira",))
    with transaction(conn):
        record_publish(conn, CONFIG, REF, "theo", 1400)
    hold(conn)
    publish_by_decision(conn, add_card(conn))
    row = conn.execute("SELECT reviewed_at, held_at FROM review_prs").fetchone()
    assert tuple(row) == (1700, None)


def test_a_backport_or_a_closed_pr_takes_no_publish_from_a_card(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path, base="release/1")
    decision = add_card(conn)
    with pytest.raises(ReviewError, match="backport"):
        publish_by_decision(conn, decision, Config(backport_bases=("release/*",)))
    with transaction(conn):
        conn.execute("UPDATE review_prs SET closed_at = 1")
    with pytest.raises(ReviewError, match="not an open PR"):
        publish_by_decision(conn, decision)
