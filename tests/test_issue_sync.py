import sqlite3
from collections.abc import Generator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import assert_given_at_next_turn

import bridge.issue_sync as issue_sync
from bridge.cli import main
from bridge.config import Config, map_toml_to_config
from bridge.db import connect, transaction
from bridge.issue_sync import (
    Comment,
    Evidence,
    GitHubError,
    GitHubPr,
    IssueComments,
    IssueInProgress,
    LinearError,
    LinearIssue,
    Move,
    PrEvidence,
    Skip,
    StateChange,
    SyncReport,
    TeamState,
    decide_move,
    log_path,
    map_pr_to_issue_keys,
    run_issue_sync,
)
from bridge.review_owner import Owner

CONFIG = Config(
    issue_prefixes=("PROJ", "OPS", "WEB"),
    review_org="Org",
    review_author="Me",
    grooming_states=("grooming", "technical design"),
)
NOW = 1_800_000_000_000
PREFIXES = CONFIG.issue_prefixes
PROJ_STATES = tuple(
    TeamState(f"s-{name}", name, kind)
    for name, kind in (
        ("Backlog", "backlog"),
        ("Triage", "triage"),
        ("Grooming", "unstarted"),
        ("Technical Design", "unstarted"),
        ("Blocked", "unstarted"),
        ("Todo", "unstarted"),
        ("In Progress", "started"),
        ("In Review", "started"),
        ("QA", "started"),
        ("Done", "completed"),
        ("Canceled", "canceled"),
        ("Duplicate", "duplicate"),
    )
)


def state(name: str, states: tuple[TeamState, ...] = PROJ_STATES) -> TeamState:
    return next(s for s in states if s.name == name)


def issue(name: str, key: str = "PROJ-1", states: tuple[TeamState, ...] = PROJ_STATES) -> LinearIssue:
    return LinearIssue(id=f"id-{key}", key=key, state=state(name, states), team_states=states)


def pr_evidence(state_: str, draft: bool = False, closes: bool = True, into_default: bool = True) -> PrEvidence:
    return PrEvidence(
        ref="pr:Org/app#1",
        url="https://github.com/Org/app/pull/1",
        state=state_,
        draft=draft,
        closes=closes,
        into_default=state_ == "MERGED" and into_default,
    )


def target_of(decision: Move | Skip | None) -> str | None:
    assert decision is None or isinstance(decision, Move), decision
    return decision.to_state.name if decision else None


def github_pr(
    number: int = 1,
    title: str = "Some change",
    head: str = "dev/x",
    body: str = "",
    state_: str = "OPEN",
    draft: bool = False,
    base: str = "main",
    author: str = "Me",
) -> GitHubPr:
    return GitHubPr(
        repo="Org/app",
        number=number,
        title=title,
        url=f"https://github.com/Org/app/pull/{number}",
        state=state_,
        draft=draft,
        body=body,
        head=head,
        base=base,
        default_branch="main",
        author=author,
    )


def test_a_merged_pr_that_fixes_the_issue_moves_it_to_done() -> None:
    evidence = Evidence(prs=[pr_evidence("MERGED")])
    assert target_of(decide_move(issue("Backlog"), evidence)) == "Done"


def test_an_open_ready_pr_moves_it_to_in_review_or_in_progress_where_the_team_has_no_review_state() -> None:
    evidence = Evidence(prs=[pr_evidence("OPEN")])
    assert target_of(decide_move(issue("Todo"), evidence)) == "In Review"
    no_review = tuple(s for s in PROJ_STATES if s.name != "In Review")
    assert target_of(decide_move(issue("Todo", states=no_review), evidence)) == "In Progress"


def test_a_draft_pr_or_a_live_session_on_its_branch_moves_it_to_in_progress() -> None:
    assert target_of(decide_move(issue("Backlog"), Evidence(prs=[pr_evidence("OPEN", draft=True)]))) == ("In Progress")
    on_branch = Evidence(sessions=["a live session on branch dev/proj-1"])
    assert target_of(decide_move(issue("Blocked"), on_branch)) == "In Progress"
    assert target_of(decide_move(issue("Todo"), on_branch)) == "In Progress"


def test_a_leads_work_label_alone_moves_nothing_as_with_proj_57() -> None:
    """PROJ-57 went from Todo to In Progress because a lead's open work named it, while nobody worked on it."""
    assert decide_move(issue("Todo"), Evidence(labels=["charlie's live work 'permission rollout'"])) is None
    assert decide_move(issue("Triage"), Evidence(labels=["alex's live work 'x'"])) is None


def test_an_open_pr_next_to_a_merged_one_keeps_the_issue_out_of_done() -> None:
    evidence = Evidence(prs=[pr_evidence("MERGED"), pr_evidence("OPEN")])
    assert target_of(decide_move(issue("Backlog"), evidence)) == "In Review"


def test_it_never_moves_backwards() -> None:
    assert decide_move(issue("In Review"), Evidence(prs=[pr_evidence("OPEN", draft=True)])) is None
    assert decide_move(issue("In Progress"), Evidence(sessions=["w"])) is None
    assert decide_move(issue("In Review"), Evidence(prs=[pr_evidence("OPEN")])) is None


@pytest.mark.parametrize("name", ["Done", "Canceled", "Duplicate"])
def test_done_canceled_and_duplicate_issues_are_never_moved(name: str) -> None:
    assert (
        decide_move(issue(name), Evidence(prs=[pr_evidence("OPEN")], labels=["w"], sessions=["s"]), "In Progress")
        is None
    )


def test_merged_prs_that_are_only_part_of_it_move_nothing_until_work_goes_on() -> None:
    """An issue was set to Backlog by hand, two parts merged and nobody on the rest; the sweep put it back."""
    merged = pr_evidence("MERGED", closes=False)
    assert decide_move(issue("Backlog"), Evidence(prs=[merged, pr_evidence("CLOSED")])) is None
    draft = Evidence(prs=[merged, pr_evidence("OPEN", draft=True)])
    assert target_of(decide_move(issue("Backlog"), draft)) == "In Progress"
    on_branch = Evidence(prs=[merged], sessions=["a live session on branch dev/proj-1"])
    assert target_of(decide_move(issue("Backlog"), on_branch)) == "In Progress"


def test_a_pr_merged_into_another_branch_does_not_make_it_done() -> None:
    evidence = Evidence(prs=[pr_evidence("MERGED", into_default=False)])
    assert decide_move(issue("Todo"), evidence) is None


def test_only_closed_unmerged_prs_move_nothing() -> None:
    assert decide_move(issue("Backlog"), Evidence(prs=[pr_evidence("CLOSED")])) is None


def test_a_work_label_or_a_live_branch_session_holds_done_back() -> None:
    labelled = Evidence(prs=[pr_evidence("MERGED")], labels=["alex's live work 'sizing'"])
    on_branch = Evidence(prs=[pr_evidence("MERGED")], sessions=["a live session on branch dev/proj-1"])
    assert decide_move(issue("Todo"), labelled) is None
    assert target_of(decide_move(issue("Todo"), on_branch)) == "In Progress"
    assert target_of(decide_move(issue("Todo"), Evidence(prs=[pr_evidence("MERGED")]))) == "Done"


@pytest.mark.parametrize("name", ["Grooming", "Technical Design"])
def test_grooming_issues_are_never_moved(name: str) -> None:
    evidence = Evidence(prs=[pr_evidence("OPEN")])
    skipped = decide_move(issue(name), evidence, grooming_states=CONFIG.grooming_states)
    assert isinstance(skipped, Skip) and skipped.grooming and skipped.reason.startswith("skipped (grooming rule)")


def test_an_issue_set_back_by_hand_after_a_sync_move_is_left_alone() -> None:
    evidence = Evidence(prs=[pr_evidence("OPEN")])
    skipped = decide_move(issue("Todo"), evidence, moved_before="In Review")
    assert isinstance(skipped, Skip) and "set back by hand" in skipped.reason
    assert target_of(decide_move(issue("In Progress"), evidence, moved_before="In Progress")) == "In Review"
    merged = Evidence(prs=[pr_evidence("MERGED")])
    assert target_of(decide_move(issue("Todo"), merged, moved_before="In Review")) == "Done", "new evidence"


def test_a_state_with_no_place_in_the_order_is_skipped() -> None:
    skipped = decide_move(issue("QA"), Evidence(prs=[pr_evidence("MERGED")]))
    assert isinstance(skipped, Skip)


def test_a_pr_names_issues_by_branch_title_and_linked_body_words_and_finishes_only_those_after_a_closing_word() -> None:
    pr = github_pr(
        title="PROJ-1: the change",
        head="me/proj-2-the-change",
        body="Fixes [PROJ-3](https://linear.app/x/issue/PROJ-3/slug), PROJ-4\n"
        "Part of PROJ-5. Refs: OPS-6\nDeferred to PROJ-7; relevant to WEB-8.",
    )
    assert map_pr_to_issue_keys(pr, PREFIXES) == {
        "PROJ-1": False,
        "PROJ-2": False,
        "PROJ-3": True,
        "PROJ-4": True,
        "PROJ-5": False,
        "OPS-6": False,
    }


def test_a_body_part_of_overrides_the_title_and_branch() -> None:
    pr = github_pr(title="PROJ-1: first step", head="me/proj-1-first", body="Part of PROJ-1.")
    assert map_pr_to_issue_keys(pr, PREFIXES) == {"PROJ-1": False}


def test_one_of_several_prs_is_part_of_the_issue_and_the_last_one_finishes_it() -> None:
    first = github_pr(head="theo/proj-1-gate", body="🤖 Claude: First of four PRs for PROJ-1. This one adds the gate.")
    last = github_pr(head="theo/proj-1-pages", body="Last of four PRs for PROJ-1.")
    assert map_pr_to_issue_keys(first, PREFIXES) == {"PROJ-1": False}
    assert map_pr_to_issue_keys(last, PREFIXES) == {"PROJ-1": True}


def test_an_open_ready_pr_that_is_only_part_of_the_issue_keeps_it_in_progress() -> None:
    evidence = Evidence(prs=[pr_evidence("OPEN", closes=False)])
    assert target_of(decide_move(issue("Todo"), evidence)) == "In Progress"
    assert decide_move(issue("In Progress"), evidence) is None


def test_a_closing_list_ends_at_the_sentence_or_line_end() -> None:
    pr = github_pr(
        body="Fixes PROJ-1.\n\nPROJ-2 remains deferred. Closes PROJ-3; PROJ-4 is next.\nFixes PROJ-5\nPROJ-6"
    )
    assert map_pr_to_issue_keys(pr, PREFIXES) == {"PROJ-1": True, "PROJ-3": True, "PROJ-5": True}


def test_linear_reports_not_found_only_when_it_says_so() -> None:
    assert issue_sync.map_linear_error_to_result({"message": "Entity not found: Issue"}) == issue_sync.NOT_FOUND
    failure = {"message": "Internal server error", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}
    assert issue_sync.map_linear_error_to_result(failure).startswith("linear error: INTERNAL_SERVER_ERROR")


def test_keys_need_a_boundary_and_title_keys_are_case_sensitive() -> None:
    pr = github_pr(title="openai-4 and proj-9 in prose", head="dev/x", body="Fixes PROJ-12")
    assert map_pr_to_issue_keys(pr, PREFIXES) == {"PROJ-12": True}


class FakeLinear:
    def __init__(
        self,
        issues: dict[str, LinearIssue | str],
        fail_moves: bool = False,
        later: dict[str, LinearIssue | str] | None = None,
    ) -> None:
        self.issues = issues
        self.fail_moves = fail_moves
        self.later = later
        """What every read after the first sees: someone changed Linear in between."""
        self.moves: list[tuple[str, str]] = []
        self.comments: dict[str, IssueComments] = {}
        self.comment_reads: list[list[str]] = []
        self.ready: dict[str, str | None] | LinearError = {}
        """Each issue in a ready state and its project, or the error reading them raises."""
        self.ready_reads: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        self.projects: dict[str, str | None] = {}
        self.project_reads: list[list[str]] = []
        self.history: dict[str, StateChange | None] | LinearError = {}
        """Each issue's last state change; a missing one has none."""
        self.history_reads: list[list[str]] = []
        self.in_progress: list[IssueInProgress] | LinearError = []

    def fetch_issues_in_progress(self, teams: tuple[str, ...]) -> list[IssueInProgress]:
        if isinstance(self.in_progress, LinearError):
            raise self.in_progress
        return self.in_progress

    def fetch_comments(self, issue_ids: list[str]) -> dict[str, IssueComments]:
        self.comment_reads.append(issue_ids)
        return {i: self.comments[i] for i in issue_ids if i in self.comments}

    def fetch_issues(self, keys: list[str]) -> dict[str, LinearIssue | str]:
        found = {k: self.issues.get(k, issue_sync.NOT_FOUND) for k in keys}
        if self.later is not None:
            self.issues = self.later
        return found

    def fetch_keys_in_states(self, states: tuple[str, ...], teams: tuple[str, ...]) -> dict[str, str | None]:
        self.ready_reads.append((states, teams))
        if isinstance(self.ready, LinearError):
            raise self.ready
        return self.ready

    def fetch_issue_projects(self, keys: list[str]) -> dict[str, str | None]:
        self.project_reads.append(keys)
        return {k: self.projects.get(k) for k in keys}

    def fetch_last_state_changes(self, keys: list[str]) -> dict[str, StateChange | None]:
        self.history_reads.append(keys)
        if isinstance(self.history, LinearError):
            raise self.history
        return {k: self.history.get(k) for k in keys}

    def move(self, issue_id: str, state_id: str) -> str:
        if self.fail_moves:
            raise LinearError("linear HTTP 500")
        self.moves.append((issue_id, state_id))
        return state_id


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[sqlite3.Connection]:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_CONFIG", str(tmp_path / "config.toml"))
    c = connect(tmp_path / "bridge.db")
    with transaction(c):
        c.execute(
            "INSERT INTO surfaces (surface, agterm_session, handle, updated_at) VALUES ('s-alex', 't', 'alex', 0)"
        )
        c.execute(
            "INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, branch, status, "
            "first_seen_at, last_observed_at) "
            "VALUES ('i-alex', 4242, 1, 'c-alex', 's-alex', 'me/proj-2-sizing', 'idle', 0, 0)"
        )
        c.execute(
            "INSERT INTO conversations (conversation_id, instance_id, first_seen_at, last_seen_at) "
            "VALUES ('c-alex', 'i-alex', 0, 0)"
        )
        c.execute(
            "INSERT INTO leads (name, display_name, scope, linear_refs, tint, surface, created_at) "
            "VALUES ('alex', 'Alex', 's', '[]', 'blue', 's-alex', 0)"
        )
        c.execute(
            "INSERT INTO lead_work (lead, name, refs, created_at, updated_at) "
            "VALUES ('alex', 'Sizing', '[\"issue:PROJ-2\"]', 0, 0)"
        )
    yield c
    c.close()


def sweep_prs() -> list[GitHubPr]:
    return [
        github_pr(1, title="PROJ-1: ready", head="me/proj-1", body="Fixes PROJ-1"),
        github_pr(2, title="Someone else's", body="Fixes PROJ-3", author="Other"),
        github_pr(3, title="Unknown", body="Fixes PROJ-404"),
    ]


def test_a_sweep_moves_logs_and_tells_the_owning_lead_once(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute('UPDATE lead_work SET refs = \'["issue:PROJ-1", "issue:PROJ-2"]\'')
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1"), "PROJ-2": issue("Todo", "PROJ-2")})
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert linear.moves == [("id-PROJ-1", "s-In Review"), ("id-PROJ-2", "s-In Progress")]
    assert not report.errors, "PROJ-404 is not in Linear: nothing to log, and PROJ-3's PR is not ours"
    log = log_path().read_text()
    assert "PROJ-1 Backlog -> In Review | open PR https://github.com/Org/app/pull/1" in log
    assert "PROJ-2 Todo -> In Progress" in log
    bodies = [str(r[0]) for r in conn.execute("SELECT body FROM messages")]
    assert len(bodies) == 1 and "PROJ-1: Backlog → In Review" in bodies[0] and "PROJ-2: Todo → In Progress" in bodies[0]
    assert bodies[0].startswith(issue_sync.MOVES_HEAD + "\n"), "a move on work reads as before"
    assert_given_at_next_turn(conn, "c-alex", "PROJ-1: Backlog → In Review")
    again = run_issue_sync(
        conn,
        CONFIG,
        NOW,
        dry_run=False,
        fetch_prs=lambda _c, _n: sweep_prs(),
        linear=FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1"), "PROJ-2": issue("In Progress", "PROJ-2")}),
    )
    assert [s.key for s in again.skips] == ["PROJ-1"], "moved back by hand after the first sweep"


def test_a_grooming_issue_with_work_is_never_moved_and_its_lead_hears_once(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("UPDATE lead_work SET refs = '[\"issue:PROJ-2\"]'")
    for _ in range(2):
        linear = FakeLinear({"PROJ-2": issue("Grooming", "PROJ-2")})
        report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
        assert linear.moves == [] and [s.key for s in report.skips] == ["PROJ-2"]
    bodies = [str(r[0]) for r in conn.execute("SELECT body FROM messages")]
    assert len(bodies) == 1 and "in a grooming state" in bodies[0] and "- PROJ-2" in bodies[0]


def test_an_issue_assigned_to_a_colleague_is_never_moved_nor_told_about(conn: sqlite3.Connection) -> None:
    """PROJ-77's shape: a colleague's issue that the owner's merged PRs fix, in Technical Design or Backlog."""
    with transaction(conn):
        conn.execute('UPDATE lead_work SET refs = \'["issue:PROJ-1", "issue:PROJ-2"]\'')
    kai = {"assignee": "Kai Doe", "assignee_is_me": False}
    for _ in range(2):
        linear = FakeLinear(
            {
                "PROJ-1": replace(issue("Backlog", "PROJ-1"), **kai),
                "PROJ-2": replace(issue("Technical Design", "PROJ-2"), **kai),
            }
        )
        report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
        assert linear.moves == [] and not report.moves
        assert {s.key: s.grooming for s in report.skips} == {"PROJ-1": False, "PROJ-2": False}
        assert all("assigned to Kai Doe" in s.reason for s in report.skips)
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0, "no moved-issues or 'work exists' note"


def test_a_move_and_a_grooming_note_reach_the_lead_above_the_worker_that_wrote_the_prs_branch(
    conn: sqlite3.Connection,
) -> None:
    """The PR is not in the review queue and its branch does not name the issue: only its head finds the writer."""
    with transaction(conn):
        conn.execute("DELETE FROM lead_work")
        conn.execute(
            "INSERT INTO surfaces (surface, agterm_session, handle, updated_at) VALUES ('s-w', 't-w', 'worker', 0)"
        )
        conn.execute(
            "INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, repo, branch, status, "
            "first_seen_at, last_observed_at) VALUES ('i-w', 4343, 1, 'c-w', 's-w', 'Org/app', 'dev/q', 'idle', 0, 0)"
        )
        conn.execute(
            "INSERT INTO conversations (conversation_id, instance_id, first_seen_at, last_seen_at) "
            "VALUES ('c-w', 'i-w', 0, 0)"
        )
        conn.execute("INSERT INTO review_branch_writes VALUES ('c-w', 'dev/q', 1, '')")
        conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('t-w', 't')")
    prs = [github_pr(5, head="dev/q", body="Fixes PROJ-5"), github_pr(6, head="dev/q", body="Fixes PROJ-6")]
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5"), "PROJ-6": issue("Grooming", "PROJ-6")})
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: prs, linear=linear)
    assert [m.key for m in report.applied] == ["PROJ-5"]
    recipients = [str(r[0]) for r in conn.execute("SELECT handle FROM message_recipients")]
    bodies = " ".join(str(r[0]) for r in conn.execute("SELECT body FROM messages"))
    assert recipients == ["alex", "alex"] and "PROJ-5: Todo" in bodies and "- PROJ-6" in bodies


def test_an_issue_assigned_to_the_owner_or_to_no_one_moves_as_before() -> None:
    evidence = Evidence(prs=[pr_evidence("OPEN")])
    mine = replace(issue("Todo"), assignee="Theo", assignee_is_me=True)
    assert target_of(decide_move(mine, evidence)) == "In Review"
    assert target_of(decide_move(issue("Todo"), evidence)) == "In Review"
    unread = replace(issue("Todo"), assignee="Kai Doe")
    assert isinstance(decide_move(unread, evidence), Skip), "an assignee not known to be the owner is a colleague"


def test_linears_answer_says_whose_issue_it_is() -> None:
    node: dict[str, object] = {
        "id": "x", "state": {"id": "s", "name": "Todo", "type": "unstarted"},
        "team": {"states": {"nodes": [{"id": "s", "name": "Todo", "type": "unstarted"}]}},
    }  # fmt: skip
    theirs = issue_sync.map_node_to_linear_issue({**node, "assignee": {"name": "Kai", "isMe": False}}, "PROJ-1")
    mine = issue_sync.map_node_to_linear_issue({**node, "assignee": {"name": "Theo", "isMe": True}}, "PROJ-1")
    nobody = issue_sync.map_node_to_linear_issue({**node, "assignee": None}, "PROJ-1")
    assert [(i.assignee, i.assignee_is_me) for i in (theirs, mine, nobody) if isinstance(i, LinearIssue)] == [
        ("Kai", False),
        ("Theo", True),
        (None, False),
    ]
    assert "assignee { name isMe }" in issue_sync._ISSUE_FIELDS  # pyright: ignore[reportPrivateUsage]


def test_a_failed_move_is_logged_and_told_to_no_one(conn: sqlite3.Connection) -> None:
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1")}, fail_moves=True)
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert [e.key for e in report.errors] == ["PROJ-1"] and not report.applied
    assert "ERROR issue sync: PROJ-1 not moved to In Review: linear HTTP 500" in log_path().read_text()
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_a_state_changed_since_the_read_is_not_overwritten(conn: sqlite3.Connection) -> None:
    linear = FakeLinear(
        {"PROJ-1": issue("Backlog", "PROJ-1"), "PROJ-2": issue("Todo", "PROJ-2")},
        later={"PROJ-1": issue("Done", "PROJ-1"), "PROJ-2": issue("Todo", "PROJ-2")},
    )
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert linear.moves == [("id-PROJ-2", "s-In Progress")] and [m.key for m in report.applied] == ["PROJ-2"]


def test_a_sweep_moves_nothing_on_a_leads_work_label_alone(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("UPDATE instances SET branch = 'main'")
    linear = FakeLinear({"PROJ-2": issue("Todo", "PROJ-2")})
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert not report.moves and not linear.moves


def test_a_sweep_already_running_makes_another_move_nothing(conn: sqlite3.Connection) -> None:
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1")})
    with issue_sync.hold_sweep_lock() as held:
        assert held
        report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert not linear.moves and "another issue sync" in report.note


def test_a_linear_read_error_skips_that_issue_only(conn: sqlite3.Connection) -> None:
    linear = FakeLinear({"PROJ-1": "linear failed: TimeoutError", "PROJ-2": issue("Backlog", "PROJ-2")})
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert [e.key for e in report.errors] == ["PROJ-1"]
    assert linear.moves == [("id-PROJ-2", "s-In Progress")]


def test_a_github_error_moves_nothing(conn: sqlite3.Connection) -> None:
    def failing(_c: Config, _n: int) -> list[GitHubPr]:
        raise issue_sync.GitHubError("gh failed: HTTP 502")

    linear = FakeLinear({"PROJ-2": issue("Backlog", "PROJ-2")})
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=failing, linear=linear)
    assert report.failed and not linear.moves


def test_a_dry_run_writes_nothing(conn: sqlite3.Connection) -> None:
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1"), "PROJ-2": issue("Todo", "PROJ-2")}, fail_moves=True)
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=True, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert [(m.key, m.to_state.name) for m in report.moves] == [("PROJ-1", "In Review"), ("PROJ-2", "In Progress")]
    assert not report.errors and not log_path().exists()
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_cli_dry_run_prints_the_moves(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config.toml").write_text(
        'issue_prefixes = ["PROJ"]\nreview_org = "Org"\nreview_author = "Me"\nlinear_api_key_file = "/nonexistent"\n'
        'grooming_states = ["Grooming"]\n'
    )
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1"), "PROJ-2": issue("Grooming", "PROJ-2")}, fail_moves=True)

    def fetch_prs(_config: Config, _now: int) -> list[GitHubPr]:
        return sweep_prs()

    def read_key(_config: Config) -> tuple[str | None, str | None]:
        return "k" * 40, None

    def make_linear(_key: str) -> FakeLinear:
        return linear

    monkeypatch.setattr(issue_sync, "fetch_my_prs", fetch_prs)
    monkeypatch.setattr(issue_sync, "read_linear_key", read_key)
    monkeypatch.setattr(issue_sync, "LinearApi", make_linear)
    assert main(["issue-sync", "--dry-run"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "would move PROJ-1: Backlog -> In Review | open PR https://github.com/Org/app/pull/1",
        "skip PROJ-2: skipped (grooming rule): Grooming → In Progress; a live session on branch me/proj-2-sizing",
        "1 would move, 1 skipped, 0 errors",
    ]
    assert not log_path().exists()


QUESTIONS = replace(CONFIG, grooming_bot="Groomer", grooming_questions_re=r"^(\d+) open questions?\b")
HOUR = 3600 * 1000


def comment(cid: str, at: str, body: str, author: str = "Groomer") -> Comment:
    return Comment(cid, f"day-1 {at}", body, frozenset({author.lower()}))


def questions_linear(*comments: Comment, state_: str = "Grooming") -> FakeLinear:
    linear = FakeLinear({"PROJ-2": issue(state_, "PROJ-2")})
    linear.comments["id-PROJ-2"] = IssueComments("https://tracker.example/PROJ-2", tuple(comments))
    return linear


def sweep(conn: sqlite3.Connection, linear: FakeLinear, at: int, config: Config = QUESTIONS) -> list[tuple[str, str]]:
    """Each message this sweep sent: to whom, and its text."""
    before = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
    run_issue_sync(conn, config, at, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    rows = conn.execute(
        "SELECT r.handle, m.body FROM messages m JOIN message_recipients r ON r.message_id = m.id WHERE m.id > ?",
        (before,),
    )
    return [(str(r[0]), str(r[1])) for r in rows]


def test_the_bots_questions_reach_the_lead_once_and_once_more_after_two_hours_unanswered(
    conn: sqlite3.Connection,
) -> None:
    asked = comment("c1", "09:00", "2 open questions -> Grooming.\n\n- Which store?")
    linear = questions_linear(comment("c0", "08:00", "Size: small", author="Theo"), asked)
    first = sweep(conn, linear, NOW)
    grooming_note, questions = first
    assert grooming_note[0] == "alex" and "in a grooming state" in grooming_note[1]
    assert questions[0] == "alex" and "Groomer has open questions" in questions[1]
    assert "- PROJ-2: 2 open questions https://tracker.example/PROJ-2" in questions[1]
    assert sweep(conn, linear, NOW + HOUR) == []
    reminder = sweep(conn, linear, NOW + 2 * HOUR)
    assert len(reminder) == 1 and "- PROJ-2: 2 open questions, still unanswered" in reminder[0][1]
    assert sweep(conn, linear, NOW + 30 * HOUR) == []


def test_a_newer_question_comment_is_told_once_more(conn: sqlite3.Connection) -> None:
    first = comment("c1", "09:00", "2 open questions -> Grooming.")
    sweep(conn, questions_linear(first), NOW)
    answer = comment("c2", "09:30", "The first store.", author="Theo")
    again = comment("c3", "10:00", "1 open question -> Grooming.")
    told = sweep(conn, questions_linear(first, answer, again), NOW + HOUR)
    assert len(told) == 1 and "- PROJ-2: 1 open question https://" in told[0][1]
    assert sweep(conn, questions_linear(first, answer, again), NOW + HOUR + 1) == []


def test_the_rest_of_a_split_assessment_is_no_answer_but_a_reply_or_no_questions_is(conn: sqlite3.Connection) -> None:
    asked = comment("c1", "09:00", "4 open questions -> Grooming. (part 1/2)")
    rest = comment("c2", "09:00", "Assessment continued (part 2/2).")
    assert "4 open questions" in sweep(conn, questions_linear(asked, rest), NOW)[-1][1]
    reply = comment("c3", "09:30", "Answers below.", author="Theo")
    assert sweep(conn, questions_linear(asked, rest, reply), NOW + 3 * HOUR) == []
    settled = comment("c4", "10:00", "0 open questions -> Grooming.")
    assert sweep(conn, questions_linear(asked, rest, reply, settled), NOW + 6 * HOUR) == []


def test_questions_on_an_issue_no_lead_owns_go_to_the_assistant(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM lead_work")
        conn.execute("UPDATE instances SET branch = 'main'")
        conn.execute(
            "INSERT INTO surfaces (surface, agterm_session, handle, updated_at) VALUES ('s-aide', 't-a', 'aide', 0)"
        )
        conn.execute(
            "INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, status, "
            "first_seen_at, last_observed_at) VALUES ('i-aide', 4545, 1, 'c-aide', 's-aide', 'idle', 0, 0)"
        )
        conn.execute(
            "INSERT INTO conversations (conversation_id, instance_id, first_seen_at, last_seen_at) "
            "VALUES ('c-aide', 'i-aide', 0, 0)"
        )
    linear = questions_linear(comment("c1", "09:00", "1 open question -> Grooming."))
    prs = [github_pr(7, title="PROJ-2 sizing", head="me/sizing")]
    run_issue_sync(conn, QUESTIONS, NOW, dry_run=False, fetch_prs=lambda _c, _n: prs, linear=linear)
    told = [(str(r[0]), str(r[1])) for r in conn.execute(
        "SELECT r.handle, m.body FROM messages m JOIN message_recipients r ON r.message_id = m.id"
    )]  # fmt: skip
    assert [h for h, b in told if "open question" in b] == ["aide"]


def test_nothing_is_read_with_the_feature_off_nor_for_an_issue_out_of_grooming(conn: sqlite3.Connection) -> None:
    asked = comment("c1", "09:00", "1 open question -> Grooming.")
    off = questions_linear(asked)
    assert not any("open question" in b for _, b in sweep(conn, off, NOW, config=CONFIG))
    assert off.comment_reads == []
    moved_on = questions_linear(asked, state_="In Progress")
    assert sweep(conn, moved_on, NOW) == [] and moved_on.comment_reads == []


def test_a_dry_run_names_who_would_hear_of_questions_and_records_nothing(conn: sqlite3.Connection) -> None:
    linear = questions_linear(comment("c1", "09:00", "1 open question -> Grooming."))
    report = run_issue_sync(conn, QUESTIONS, NOW, dry_run=True, fetch_prs=lambda _c, _n: [], linear=linear)
    assert report.questions == ["alex: - PROJ-2: 1 open question https://tracker.example/PROJ-2"]
    assert "would tell alex: - PROJ-2" in issue_sync.map_report_to_lines(report, dry_run=True)[-1]
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    assert not issue_sync.questions_told_path().exists()


def test_linears_comments_answer_is_read_with_every_name_of_the_author(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"data": {"i0": {"id": "id-1", "url": "https://tracker.example/PROJ-1", "comments": {"nodes": [
        {"id": "c1", "createdAt": "t", "body": "1 open", "user": {"name": "Groomer Bot", "displayName": "groomer"}},
        {"id": "c2", "createdAt": "t", "body": None, "user": None, "botActor": {"name": "Tracker App"}},
    ]}}}}  # fmt: skip
    api = issue_sync.LinearApi("k")

    def post(_payload: dict[str, object]) -> object:
        return answer

    monkeypatch.setattr(api, "_post", post)
    found = api.fetch_comments(["id-1"])["id-1"]
    assert [(c.id, c.body, set(c.authors)) for c in found.newest] == [
        ("c1", "1 open", {"groomer bot", "groomer"}),
        ("c2", "", {"tracker app"}),
    ]


def test_a_questions_pattern_that_does_not_compile_or_count_is_refused() -> None:
    with pytest.raises(ValueError, match="grooming_questions_re is not a valid"):
        map_toml_to_config({"grooming_questions_re": "(unclosed"})
    with pytest.raises(ValueError, match="group 1"):
        map_toml_to_config({"grooming_questions_re": r"^\d+ open questions?"})


def test_a_sweep_that_planned_from_an_older_told_file_sends_nothing_twice(conn: sqlite3.Connection) -> None:
    linear = questions_linear(comment("c1", "09:00", "1 open question -> Grooming."))
    planned = issue_sync.plan_question_notices(
        conn, QUESTIONS, linear, {"PROJ-2": issue("Grooming", "PROJ-2")}, {}, NOW, dry_run=False
    )
    assert len(planned) == 1 and len(sweep(conn, linear, NOW)) == 2
    assert issue_sync.tell_of_questions(conn, QUESTIONS, planned, NOW) == ([], [])


def test_a_long_list_of_questions_is_split_and_every_issue_is_told(conn: sqlite3.Connection) -> None:
    alex = Owner("alex", "c-alex", "s-alex", "alex", "lead")
    notices = [
        issue_sync.QuestionNotice(f"c{n}", f"- PROJ-{n}: 1 open question https://tracker.example/{'x' * 80}", alex,
                                  "alex", reminder=False)
        for n in range(60)
    ]  # fmt: skip
    sent, lines = issue_sync.tell_of_questions(conn, QUESTIONS, notices, NOW)
    bodies = "\n".join(str(r[0]) for r in conn.execute("SELECT body FROM messages"))
    assert len(sent) > 1 and len(lines) == 60 and all(n.line in bodies for n in notices)
    assert len(issue_sync.read_questions_told()) == 60


def test_a_told_entry_it_cannot_read_stays_silent(conn: sqlite3.Connection) -> None:
    issue_sync.questions_told_path().write_text('{"c1": {"told_at": null}, "c2": "x"}')
    assert issue_sync.read_questions_told() == {
        "c1": {"told_at": 0, "reminded": 1},
        "c2": {"told_at": 0, "reminded": 1},
    }
    assert sweep(conn, questions_linear(comment("c1", "09:00", "1 open question -> Grooming.")), NOW)[1:] == []


READY = replace(
    CONFIG, grooming_states=("grooming",), ready_states=("todo", "technical design"), grooming_bot="Groomer"
)
READY_WHY = "ready after grooming; Shop is Alex's project"
HOUR_MS = 3_600_000


def handoff(to: str = "Todo", hours_ago: float = 1, by: str = "groomer", from_: str = "Grooming") -> StateChange:
    return StateChange(NOW - int(hours_ago * HOUR_MS), from_, to, frozenset({by}))


def handoff_why(to: str = "Todo", project: str = "Shop") -> str:
    at = datetime.fromtimestamp((NOW - HOUR_MS) / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"ready after grooming: Groomer moved it Grooming → {to} at {at}; {project} is Alex's project"


@pytest.mark.parametrize("name", ["Todo", "Technical Design"])
def test_an_issue_ready_after_grooming_in_a_leads_project_starts_with_no_work(name: str) -> None:
    moved = decide_move(issue(name), Evidence(), None, READY.grooming_states, READY.ready_states, READY_WHY)
    assert isinstance(moved, Move) and moved.to_state.name == "In Progress" and moved.evidence == READY_WHY
    assert moved.ready


def test_work_on_a_ready_issue_moves_it_as_work_does() -> None:
    evidence = Evidence(prs=[pr_evidence("OPEN")])
    moved = decide_move(issue("Todo"), evidence, None, READY.grooming_states, READY.ready_states, READY_WHY)
    assert isinstance(moved, Move) and moved.to_state.name == "In Review" and not moved.ready


def test_a_ready_move_keeps_every_rule_of_a_move_on_work() -> None:
    def decide(found: LinearIssue, moved_before: str | None = None, why: str | None = READY_WHY) -> object:
        return decide_move(found, Evidence(), moved_before, READY.grooming_states, READY.ready_states, why)

    assert decide(issue("Grooming")) is None, "only the grooming bot moves an issue out of Grooming"
    both = decide_move(issue("Todo"), Evidence(), None, ("todo",), ("todo",), READY_WHY)
    assert both is None, "a state that is both grooming and ready stays put"
    assert decide(issue("Backlog")) is None and decide(issue("In Review")) is None
    assert decide(issue("Todo"), why=None) is None, "no lead owns its project"
    theirs = decide(replace(issue("Todo"), assignee="Kai Doe"))
    assert isinstance(theirs, Skip) and "assigned to Kai Doe" in theirs.reason
    set_back = decide(issue("Todo"), moved_before="In Progress")
    assert isinstance(set_back, Skip) and "set back by hand" in set_back.reason
    assert target_of(decide_move(issue("Todo"), Evidence(), None, (), (), READY_WHY)) is None, "no ready states"


def give_alex_the_shop(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM lead_work")
        conn.execute("UPDATE instances SET branch = 'main'")
        conn.execute("UPDATE leads SET domains = '[\"shop\"]' WHERE name = 'alex'")


def test_a_sweep_starts_the_ready_issues_of_a_leads_project_and_tells_the_lead_once(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    kai = {"assignee": "Kai Doe", "assignee_is_me": False}
    issues: dict[str, LinearIssue | str] = {
        "PROJ-5": issue("Todo", "PROJ-5"),
        "PROJ-6": issue("Todo", "PROJ-6"),
        "PROJ-7": replace(issue("Technical Design", "PROJ-7"), **kai),
        "PROJ-8": issue("Technical Design", "PROJ-8"),
    }
    linear = FakeLinear(issues)
    linear.ready = {"PROJ-5": "Shop", "PROJ-6": "Garden", "PROJ-7": "Shop", "PROJ-8": None}
    linear.history = {k: handoff() for k in issues if k != "PROJ-7"}
    linear.history["PROJ-7"] = handoff("Technical Design")
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert linear.ready_reads == [(("todo", "technical design"), ("PROJ", "OPS", "WEB"))]
    assert linear.history_reads == [["PROJ-5", "PROJ-7"]], "history is read only for a lead's ready issues"
    assert linear.moves == [("id-PROJ-5", "s-In Progress")], "PROJ-6 and PROJ-8 are in no lead's project"
    assert [(s.key, "assigned to Kai Doe" in s.reason) for s in report.skips] == [("PROJ-7", True)]
    assert f"PROJ-5 Todo -> In Progress | {handoff_why()}" in log_path().read_text()
    bodies = [str(r[0]) for r in conn.execute("SELECT body FROM messages")]
    assert len(bodies) == 1 and f"- PROJ-5: Todo → In Progress ({handoff_why()})" in bodies[0]
    assert bodies[0].startswith(issue_sync.READY_MOVES_HEAD + "\n")
    linear = FakeLinear({**issues, "PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": handoff()}
    again = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert not linear.moves and "set back by hand" in again.skips[0].reason, "even where history still shows the bot"
    linear.history = {"PROJ-5": handoff(by="theo", from_="In Progress")}
    third = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert not linear.moves and not third.moves and not third.skips
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1


def test_without_ready_states_nothing_changes(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    report = run_issue_sync(conn, CONFIG, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert linear.ready_reads == [] and not linear.moves and not report.moves and not report.skips
    assert map_toml_to_config({}).ready_states == ()
    assert map_toml_to_config({"ready_states": ["Todo"]}).ready_states == ("todo",)


def test_a_failed_read_of_the_ready_states_leaves_the_rest_of_the_sweep(conn: sqlite3.Connection) -> None:
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1")})
    linear.ready = LinearError("linear HTTP 500")
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert linear.moves == [("id-PROJ-1", "s-In Review")]
    assert [e.key for e in report.errors] == ["ready states"]
    assert "reading the issues in ready states failed: linear HTTP 500" in log_path().read_text()


def test_linear_is_asked_for_the_ready_states_page_by_page(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
        {"issues": {"nodes": [{"identifier": "PROJ-5", "project": {"name": "Shop"}}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}},
        {"issues": {"nodes": [{"identifier": "PROJ-6", "project": None}], "pageInfo": {"hasNextPage": False}}},
    ]  # fmt: skip
    asked: list[dict[str, object]] = []

    def answer(_self: object, _query: str, variables: dict[str, object]) -> object:
        asked.append(variables)
        return pages[len(asked) - 1]

    monkeypatch.setattr(issue_sync.LinearApi, "query", answer)
    found = issue_sync.LinearApi("key").fetch_keys_in_states(("todo",), ("PROJ",))
    assert found == {"PROJ-5": "Shop", "PROJ-6": None}
    assert [a["after"] for a in asked] == [None, "c1"]
    assert asked[0]["states"] == [{"name": {"eqIgnoreCase": "todo"}}] and asked[0]["teams"] == ["PROJ"]


def test_a_project_two_leads_hold_starts_nothing(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    with transaction(conn):
        conn.execute(
            "INSERT INTO leads (name, display_name, scope, linear_refs, tint, surface, created_at, domains) "
            "VALUES ('bea', 'Bea', 's', '[]', 'green', 's-bea', 0, '[\"Shop\"]')"
        )
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": handoff()}
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert not linear.moves and not report.moves and not report.skips and linear.history_reads == []


def test_a_priority_projects_whole_list_places_a_ready_issue_not_the_ready_part_of_it(conn: sqlite3.Connection) -> None:
    """Alex's priority project lists two Shop issues and one Garden issue: its Linear project is Shop, so another
    Garden issue is not Alex's, however few of the listed issues are ready."""
    give_alex_the_shop(conn)
    with transaction(conn):
        conn.execute("UPDATE leads SET domains = '[\"shop-work\"]' WHERE name = 'alex'")
        conn.execute(
            "INSERT INTO project_priority (position, name, issue_keys, set_at, set_by) "
            "VALUES (1, 'shop-work', '[\"PROJ-1\", \"PROJ-2\", \"PROJ-3\"]', 0, 'owner')"
        )
    linear = FakeLinear({"PROJ-3": issue("Todo", "PROJ-3"), "PROJ-9": issue("Todo", "PROJ-9")})
    linear.ready = {"PROJ-3": "Garden", "PROJ-9": "Garden"}
    linear.projects = {"PROJ-1": "Shop", "PROJ-2": "Shop", "PROJ-3": "Garden"}
    linear.history = {"PROJ-3": handoff(), "PROJ-9": handoff()}
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert linear.moves == [("id-PROJ-3", "s-In Progress")], "PROJ-3 is listed in Alex's project; PROJ-9 is not Alex's"
    assert [m.evidence for m in report.applied] == [handoff_why(project="shop-work")]
    assert linear.project_reads == [["PROJ-1", "PROJ-2"]], "only the listed issues not known yet"


def test_a_dry_run_with_ready_states_moves_logs_and_tells_nothing(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")}, fail_moves=True)
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": handoff()}
    report = run_issue_sync(conn, READY, NOW, dry_run=True, fetch_prs=lambda _c, _n: [], linear=linear)
    assert [(m.key, m.to_state.name) for m in report.moves] == [("PROJ-5", "In Progress")]
    assert not report.errors and not log_path().exists() and not issue_sync.applied_path().exists()
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (handoff(by="theo"), "a person put it in Todo"),
        (handoff(hours_ago=48.5), "the hand-off is older than two days"),
        (None, "no state change in its history"),
        (handoff(from_="Backlog"), "the bot moved it, but not out of grooming"),
        (handoff(to="In Progress"), "its last change is not into a ready state"),
        (handoff(hours_ago=-1), "a hand-off dated ahead of this clock proves no time"),
    ],
)
def test_only_the_grooming_bots_recent_hand_off_starts_a_ready_issue(
    conn: sqlite3.Connection, change: StateChange | None, why: str
) -> None:
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": change}
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert linear.history_reads == [["PROJ-5"]]
    assert not linear.moves and not report.moves and not report.errors, why


def test_the_hand_off_window_is_set_in_days(conn: sqlite3.Connection) -> None:
    assert map_toml_to_config({}).ready_handoff_days == 2
    with pytest.raises(ValueError, match="ready_handoff_days must be at least 1"):
        map_toml_to_config({"ready_handoff_days": 0})
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": handoff(hours_ago=60)}
    week = replace(READY, ready_handoff_days=7)
    assert [
        m.key for m in run_issue_sync(conn, week, NOW, dry_run=True, linear=linear, fetch_prs=lambda _c, _n: []).moves
    ] == ["PROJ-5"]


def test_without_a_grooming_bot_no_hand_off_can_be_seen_and_nothing_starts(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": handoff()}
    report = run_issue_sync(
        conn, replace(READY, grooming_bot=""), NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear
    )
    assert not linear.moves and not report.moves
    assert linear.ready_reads == [] and linear.project_reads == [] and linear.history_reads == []


def test_a_person_moving_the_issue_on_after_the_hand_off_but_before_the_move_wins(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-5": issue("Todo", "PROJ-5")}, later={"PROJ-5": issue("Technical Design", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = {"PROJ-5": handoff()}
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear)
    assert [m.key for m in report.moves] == ["PROJ-5"] and not linear.moves and not report.applied


def test_a_failed_history_read_starts_nothing_and_leaves_the_rest_of_the_sweep(conn: sqlite3.Connection) -> None:
    give_alex_the_shop(conn)
    linear = FakeLinear({"PROJ-1": issue("Backlog", "PROJ-1"), "PROJ-5": issue("Todo", "PROJ-5")})
    linear.ready = {"PROJ-5": "Shop"}
    linear.history = LinearError("linear HTTP 500")
    report = run_issue_sync(conn, READY, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear)
    assert linear.moves == [("id-PROJ-1", "s-In Review")]
    assert [e.key for e in report.errors] == ["ready states"]
    assert "reading the history of ready issues failed: linear HTTP 500" in log_path().read_text()


def test_linears_history_gives_the_newest_state_change(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes: dict[str, object] = {
        "PROJ-5": {"history": {"nodes": [
            {"createdAt": "2026-11-24T12:12:35.433Z", "fromState": None, "toState": None, "actor": {"name": "x"}},
            {"createdAt": "2026-11-24T12:10:00Z", "fromState": {"name": "Grooming"}, "toState": {"name": "Todo"},
             "actor": {"name": "Groomer Bot", "displayName": "groomer"}, "botActor": None},
            {"createdAt": "2026-11-20T09:00:00Z", "fromState": {"name": "Backlog"}, "toState": {"name": "Grooming"},
             "actor": {"name": "Theo"}},
        ]}},
        "PROJ-6": {"history": {"nodes": []}},
        "PROJ-7": issue_sync.NOT_FOUND,
        "PROJ-8": {"history": {"nodes": [
            {"createdAt": "not a time", "fromState": {"name": "Todo"}, "toState": {"name": "Backlog"}},
            {"createdAt": "2026-11-24T12:10:00Z", "fromState": {"name": "Grooming"}, "toState": {"name": "Todo"},
             "actor": {"name": "groomer"}},
        ]}},
        "PROJ-9": {"history": {"nodes": [
            {"createdAt": "2026-11-24T12:12:00Z", "fromState": {"name": "Todo"}, "toState": None},
            {"createdAt": "2026-11-24T12:10:00Z", "fromState": {"name": "Grooming"}, "toState": {"name": "Todo"},
             "actor": {"name": "groomer"}},
        ]}},
    }  # fmt: skip

    def answer(_self: object, keys: list[str], fields: str) -> dict[str, object]:
        assert "history(first: 50)" in fields and "toState { name }" in fields
        return {k: nodes[k] for k in keys}

    monkeypatch.setattr(issue_sync.LinearApi, "fetch_issue_nodes", answer)
    found = issue_sync.LinearApi("key").fetch_last_state_changes(["PROJ-5", "PROJ-6", "PROJ-7", "PROJ-8", "PROJ-9"])
    at = int(datetime(2026, 11, 24, 12, 10, tzinfo=UTC).timestamp() * 1000)
    assert found == {
        "PROJ-5": StateChange(at, "Grooming", "Todo", frozenset({"groomer bot", "groomer"})),
        "PROJ-6": None,
        "PROJ-7": None,
        "PROJ-8": None,
        "PROJ-9": None,
    }, "a state change it cannot read hides the older hand-off behind it"
    nodes["PROJ-7"] = "linear error: INTERNAL: boom"
    with pytest.raises(LinearError, match="boom"):
        issue_sync.LinearApi("key").fetch_last_state_changes(["PROJ-7"])


DAY_MS = 24 * 3_600_000


def in_progress(key: str, days_quiet: int) -> IssueInProgress:
    return IssueInProgress(key, None, NOW - days_quiet * DAY_MS)


def test_our_issues_quiet_7_days_with_no_pr_by_anyone_are_listed_from_a_recent_sweep(conn: sqlite3.Connection) -> None:
    config = replace(CONFIG, issue_stale_list=True)
    linear = FakeLinear({})
    linear.in_progress = [
        in_progress(key, days)
        for key, days in [("PROJ-1", 30), ("PROJ-5", 10), ("PROJ-7", 8), ("PROJ-8", 9), ("PROJ-9", 40), ("PROJ-6", 2)]
    ]
    on_github: dict[str, list[GitHubPr]] = {
        "PROJ-7": [github_pr(7, title="Export", body="Fixes PROJ-7", author="Colleague")],
        "PROJ-8": [github_pr(8, title="PROJ-8 first try", state_="CLOSED"), github_pr(9, title="Mentions PROJ-80")],
        "PROJ-9": [github_pr(10, title="Part one", body="Linear: PROJ-9 (was OLD-3)", state_="MERGED")],
    }
    searched: list[str] = []

    def search(query: str) -> list[GitHubPr]:
        searched.append(query)
        return [pr for key, prs in on_github.items() if f'"{key}"' in query for pr in prs]

    run_issue_sync(
        conn, config, NOW, dry_run=False, fetch_prs=lambda _c, _n: sweep_prs(), linear=linear, search_prs=search
    )
    assert searched == [f'is:pr org:Org "{key}" in:title,body' for key in ("PROJ-5", "PROJ-7", "PROJ-8", "PROJ-9")], (
        "PROJ-1 has our open PR from the sweep; PROJ-6 changed 2 days ago"
    )
    assert issue_sync.list_stale_issue_lines(conn, NOW) == [
        "- PROJ-5, no lead's project, 10d",
        "- PROJ-8, no lead's project, 9d",
    ], "a colleague's open PR names PROJ-7 and an old merged one PROJ-9, in prose; PROJ-8 has only a closed PR"
    assert issue_sync.list_stale_issue_lines(conn, NOW + 3 * 3_600_000) == [], "no sweep for 3 h: rows are old news"


def test_a_failed_read_keeps_the_last_rows_and_with_the_key_off_nothing_is_read(conn: sqlite3.Connection) -> None:
    config = replace(CONFIG, issue_stale_list=True)
    linear = FakeLinear({})
    linear.in_progress = [in_progress("PROJ-5", 10)]
    github: list[GitHubPr] | GitHubError = []

    def search(_query: str) -> list[GitHubPr]:
        if isinstance(github, GitHubError):
            raise github
        return github

    def sync(at: int, config: Config = config) -> SyncReport:
        return run_issue_sync(
            conn, config, at, dry_run=False, fetch_prs=lambda _c, _n: [], linear=linear, search_prs=search
        )

    sync(NOW)
    linear.in_progress = LinearError("linear HTTP 500")
    failed_linear = sync(NOW + 1000)
    linear.in_progress, github = [in_progress("PROJ-5", 10)], GitHubError("gh failed: HTTP 502")
    failed_github = sync(NOW + 2000)
    off = sync(NOW + 3000, CONFIG)
    assert [s.key for s in failed_linear.errors] == ["in progress"] and not off.errors
    assert [s.key for s in failed_github.errors] == ["PROJ-5"]
    assert issue_sync.list_stale_issue_lines(conn, NOW + 3000) == ["- PROJ-5, no lead's project, 10d"]


def test_linear_is_asked_for_the_issues_in_progress_page_by_page(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
        {"issues": {"nodes": [{"identifier": "PROJ-5", "updatedAt": "2026-11-20T09:00:00.000Z",
                               "project": {"name": "Shop"}}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}},
        {"issues": {"nodes": [{"identifier": "PROJ-6", "updatedAt": "2026-11-21T09:00:00.000Z", "project": None}],
                    "pageInfo": {"hasNextPage": False}}},
    ]  # fmt: skip
    asked: list[dict[str, object]] = []

    def answer(_self: object, query: str, variables: dict[str, object]) -> object:
        assert "assignee: { isMe: { eq: true } }" in query
        asked.append(variables)
        return pages[len(asked) - 1]

    monkeypatch.setattr(issue_sync.LinearApi, "query", answer)
    found = issue_sync.LinearApi("key").fetch_issues_in_progress(("PROJ",))
    assert found == [
        IssueInProgress("PROJ-5", "Shop", 1_795_165_200_000),
        IssueInProgress("PROJ-6", None, 1_795_251_600_000),
    ]
    assert [a["after"] for a in asked] == [None, "c1"] and asked[0]["state"] == "In Progress"
