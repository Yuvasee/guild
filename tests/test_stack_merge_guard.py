import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_guard import repo
from test_reviews import CONFIG, make_pr

from bridge.db import connect, transaction
from bridge.gbridge import may_need_guard
from bridge.gitinfo import RepoFacts
from bridge.guard import (
    MERGE_CHECK_BUDGET_S,
    HostCheckout,
    find_merge_blocks,
    make_host_repo_reader,
    map_command_to_targets,
    map_stack_targets_to_pr_targets,
)
from bridge.hooks import handle_pre_tool_use
from bridge.install import list_guard_globs
from bridge.review_deps import map_markdown_to_preconditions
from bridge.review_github import GitHubError
from bridge.review_stacks import map_prs_to_dependencies
from bridge.reviews import store_open_prs

STACK = 70
NOT_FOUND = GitHubError("gh failed: gh: Not Found (HTTP 404)")


def pull(number: int, state: str = "open", merged_at: str | None = None) -> dict[str, Any]:
    return {"number": number, "state": state, "draft": False, "merged_at": merged_at, "head": {"ref": f"s/{number}"}}


def live_facts(checks: str = "SUCCESS", merge_state: str = "CLEAN", body: str = "") -> dict[str, Any]:
    head = {"commit": {"oid": "a1", "statusCheckRollup": {"state": checks}}}
    approval = {"author": {"login": "mira"}, "state": "APPROVED", "body": "", "submittedAt": "2026-11-02T10:00:00Z"}
    pr: dict[str, Any] = {
        "isDraft": False, "mergeStateStatus": merge_state, "commits": {"nodes": [head]}, "body": body,
        "reviews": {"nodes": [approval]}, "reviewThreads": {"nodes": []}, "comments": {"nodes": []},
    }  # fmt: skip
    return {"data": {"repository": {"pullRequest": pr}}}


class Team:
    """The owner's queue with one stack in it, and a GitHub that knows the stack; each read of it takes `delay_s`."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, numbers: range = range(11, 15)) -> None:
        self.web = repo(tmp_path / "web")
        self.conn = connect(tmp_path / "t.db")
        self.numbers = list(numbers)
        self.delay_s = 0.0
        self.reads: list[str] = []
        self.pulls = [pull(n) for n in self.numbers]
        self.stack_error: Exception | None = None
        self.base = "main"
        self.body = ""
        self.body_error: Exception | None = None
        prs = [
            make_pr(
                ref=f"pr:Acme/Web#{n}", repo="Acme/Web", number=n, head=f"s/{n}",
                base="main" if n == self.numbers[0] else f"s/{n - 1}",
                stack_parent=None if n == self.numbers[0] else f"pr:Acme/Web#{n - 1}",
            )
            for n in self.numbers
        ]  # fmt: skip
        with transaction(self.conn):
            store_open_prs(self.conn, prs, 500)
            self.conn.execute(
                """UPDATE review_prs SET approved_by = '["mira"]', reviewed_at = 600, merge_state = 'CLEAN',
                   merge_block = NULL, colleague_threads = '[]', colleague_comments = '[]'"""
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, ?)", (time.time_ns() // 1_000_000,)
            )
        for n in self.numbers[1:]:
            self.wait(n, f"stacked on Acme/Web#{n - 1}, which merges first")
        monkeypatch.setattr("bridge.review_github.run_gh", self.run_gh)

    def run_gh(self, args: list[str], timeout_s: float = 30) -> str:
        self.reads.append(args[1])
        time.sleep(min(self.delay_s, timeout_s))
        if self.delay_s > timeout_s:
            raise GitHubError("gh failed: TimeoutExpired")
        stack = {"number": STACK, "base": {"ref": self.base}, "open": True, "pull_requests": self.pulls}
        if args[1].startswith("repos/acme/web/stacks"):
            if self.stack_error:
                raise self.stack_error
            if args[1].endswith(f"/{STACK}"):
                return json.dumps(stack)
            if "?pull_request=" in args[1]:
                asked = int(args[1].rpartition("=")[2])
                return json.dumps([stack] if asked in [p["number"] for p in self.pulls] else [])
            raise NOT_FOUND
        if args[1] == "graphql":
            return json.dumps(live_facts())
        if self.body_error:
            raise self.body_error
        return self.body

    def update(self, number: int, sql: str) -> None:
        with transaction(self.conn):
            self.conn.execute(f"UPDATE review_prs SET {sql} WHERE number = ?", (number,))

    def wait(self, number: int, *waits: str) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE review_prs SET dep_blockers = ? WHERE number = ?", (json.dumps(waits), number))

    def refusal(self, command: str, on_host: bool = False) -> str | None:
        payload: dict[str, object] = {
            "session_id": "c", "cwd": str(self.web), "tool_name": "Bash", "tool_input": {"command": command},
        }  # fmt: skip
        host = None
        if on_host:
            facts = RepoFacts(str(self.web), "s/14", {"origin": "Acme/Web"})
            checkout = HostCheckout(str(self.web), facts, str(self.web))
            host = make_host_repo_reader([checkout], (str(self.web),), "/home/dev")
        out = handle_pre_tool_use(self.conn, payload, CONFIG, host)
        decision: dict[str, str] = json.loads(out)["hookSpecificOutput"] if out else {}
        return decision.get("permissionDecisionReason") if decision.get("permissionDecision") == "deny" else None


@pytest.fixture
def team(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Team:
    return Team(tmp_path, monkeypatch)


def test_a_ready_stack_passes_though_each_pr_waits_for_the_one_below(team: Team) -> None:
    for command in (f"gh stack merge {STACK} --squash --yes", "gh stack merge -y --merge-method squash 14"):
        assert team.refusal(command) is None, command
    assert "graphql" not in team.reads, "the fresh queue answers for ready PRs"
    assert team.refusal("gh pr merge 12") is not None, "alone, it still waits for the PR below"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("approved_by = '[]'", "not approved"),
        ("reviewed_at = NULL", "it waits for the owner to publish it"),
        ("slack_question = 'asked Mira'", "asked Mira; it can merge once they answer"),
        ("held_at = 5, held_why = 'risky'", "held for the owner's review (risky)"),
        ("handed_over_at = 5, handed_over_to = 'Mira'", "handed over to Mira"),
    ],
)
def test_a_pr_inside_the_stack_that_may_not_merge_refuses_the_whole_command(
    team: Team, monkeypatch: pytest.MonkeyPatch, change: str, reason: str
) -> None:
    team.update(12, change)
    answer = live_facts()
    answer["data"]["repository"]["pullRequest"]["reviews"]["nodes"] = []
    stub = team.run_gh

    def run_gh(args: list[str], timeout_s: float = 30) -> str:
        return json.dumps(answer) if args[1] == "graphql" else stub(args, timeout_s)

    monkeypatch.setattr("bridge.review_github.run_gh", run_gh)

    refusal = team.refusal(f"gh stack merge {STACK} --squash --yes")

    assert refusal is not None and "Acme/Web#12 is not mergeable yet" in refusal and reason in refusal
    assert team.refusal("gh stack merge 11 --yes") is None, "the PR above the chosen one is not merged"


def test_a_wait_outside_the_merged_prs_still_refuses(team: Team) -> None:
    lower = "stacked on Acme/Web#12, which merges first"
    for wait in (
        "waits for Acme/Lib#3 to merge",
        "waits for Acme/Web#14 to merge",
        "waits for Acme/Web#12 to merge, which merges after this one: a cycle no merge can start",
        "Acme/Web#12 was closed without merging",
    ):
        team.wait(13, lower, wait)
        refusal = team.refusal(f"gh stack merge {STACK} --yes")
        assert refusal is not None and "Acme/Web#13 is not mergeable yet" in refusal and wait in refusal
    team.body = "Do not merge until the reactor is cooled."
    [said] = map_markdown_to_preconditions(team.body, "Acme/Web", 13)
    team.wait(13, lower, said)
    assert said in str(team.refusal(f"gh stack merge {STACK} --yes"))
    team.body = "Merge after #11."
    team.wait(13, lower, 'waits for Acme/Web#11 to merge (its body says: "Merge after #11.")')
    assert team.refusal(f"gh stack merge {STACK} --yes") is None


def test_a_body_that_now_names_another_pr_is_read_though_its_old_wait_is_excused(team: Team) -> None:
    team.wait(13, 'waits for Acme/Web#12 to merge (its body says: "Merge after #12.")')
    team.body = "Merge after #99."
    assert "its body now says it merges after" in str(team.refusal(f"gh stack merge {STACK} --yes"))
    team.body_error = GitHubError("gh failed: TimeoutExpired")
    assert "whether its body now names another PR" in str(team.refusal(f"gh stack merge {STACK} --yes"))


def test_the_queues_own_words_for_a_stack_are_excused_and_for_a_cycle_are_not(team: Team) -> None:
    def pr(number: int, **changes: Any) -> Any:
        return make_pr(ref=f"pr:Acme/Web#{number}", repo="Acme/Web", number=number, **changes)

    stacked = map_prs_to_dependencies([pr(12), pr(13, stack_parent="pr:Acme/Web#12")], {})["pr:Acme/Web#13"]
    team.wait(13, *stacked.blockers)
    assert stacked.blockers and team.refusal(f"gh stack merge {STACK} --yes") is None
    cycle = map_prs_to_dependencies([pr(12, must_merge=("Acme/Web#13",)), pr(13, must_merge=("Acme/Web#12",))], {})[
        "pr:Acme/Web#13"
    ]
    team.wait(13, *cycle.blockers)
    assert "a cycle no merge can start" in str(team.refusal(f"gh stack merge {STACK} --yes"))


def test_a_plain_merge_beside_the_stack_ends_the_excuse(team: Team) -> None:
    assert "stacked on Acme/Web#11" in str(team.refusal(f"gh pr merge s/12 || gh stack merge {STACK} --yes"))
    assert team.refusal(f"gh pr merge 99 --help && gh stack merge {STACK} --yes") is None


def test_a_lower_pr_that_is_also_a_sibling_is_judged_once_as_part_of_the_stack(team: Team) -> None:
    team.update(13, """siblings = '["pr:Acme/Web#12"]'""")
    assert team.refusal(f"gh stack merge {STACK} --yes") is None


def test_a_stack_merges_its_open_prs_up_to_the_chosen_one(team: Team) -> None:
    team.pulls[0] = pull(11, "closed", "2026-11-02T10:00:00Z")
    targets, unread = map_stack_targets_to_pr_targets(
        map_command_to_targets("gh stack merge 13", str(team.web)), time.monotonic() + 1
    )
    assert unread is None
    assert [(t.key, t.action, t.merged_before) for t in targets] == [
        ("pr:acme/web#12", "gh pr merge", ()),
        ("pr:acme/web#13", "gh pr merge", ("acme/web#12",)),
    ]


def test_an_open_pr_outside_the_queue_refuses_a_stack_that_has_queued_ones(team: Team) -> None:
    team.pulls[1:1] = [pull(40), pull(41), pull(42, "closed", "2026-11-02T10:00:00Z")]
    refusal = team.refusal(f"gh stack merge {STACK} --yes")
    assert refusal is not None and "acme/web#40, acme/web#41 are not mergeable yet: not in the owner's" in refusal
    assert "a colleague's has to land on its own first" in refusal and "#42" not in refusal
    assert team.refusal("gh stack merge 11 --yes") is None, "they are above the chosen PR"
    with transaction(team.conn):
        team.conn.execute("UPDATE review_prs SET closed_at = 1")
    assert team.refusal(f"gh stack merge {STACK} --yes") is None, "none is queued: as a single merge outside it"


def test_a_claim_on_one_pr_or_on_the_base_refuses_the_stack(team: Team, monkeypatch: pytest.MonkeyPatch) -> None:
    def is_running(*_: object) -> bool:
        return True

    monkeypatch.setattr("bridge.guard._holder_is_running", is_running)
    for resource in ("pr:acme/web#12", "branch:acme/web:main"):
        with transaction(team.conn):
            team.conn.execute("DELETE FROM claims")
            team.conn.execute(
                "INSERT INTO claims (resource, token, holder_conversation, holder_handle, acquired_at, renewed_at, "
                "expires_at) VALUES (?, 't', 'other', 'kim', 0, 0, 0)",
                (resource,),
            )
        assert f"{resource} is reserved by session kim" in str(team.refusal(f"gh stack merge {STACK} --yes"))


def test_a_stack_that_cannot_be_read_is_refused(team: Team) -> None:
    unknown = team.refusal("gh stack merge 999 --yes")
    assert unknown is not None and "999 is neither a stack nor a stacked PR" in unknown
    for error in (GitHubError("gh failed: TimeoutExpired"), GitHubError("gh failed: gh: Bad Gateway (HTTP 502)")):
        team.stack_error = error
        refusal = team.refusal(f"gh stack merge {STACK} --yes")
        assert refusal is not None and str(error) in refusal
    team.stack_error = None
    team.pulls = [{"unexpected": 1}]
    refusal = team.refusal(f"gh stack merge {STACK} --yes")
    assert refusal is not None and "unexpected answer from GitHub: KeyError" in refusal


UNREADABLE = [
    "gh stack merge",
    "gh stack merge --yes --squash",
    "gh stack merge $N --yes",
    "gh stack merge $N --yes | sed -n 25,50p",
    'gh stack merge "$(cat n)" --yes',
    "gh stack merge my-branch",
    "GH_REPO=$R gh stack merge 70",
    "GH_HOST=git.example.com gh stack merge 70",
    "cd $DIR && gh stack merge 70",
    "false || cd /x; gh stack merge 70",
    "bash -c 'gh stack merge 70 --yes'",
    "eval gh stack merge 70",
    "echo 70 | xargs gh stack merge",
    "if gh stack merge 70 --yes; then echo done; fi",
    'out="$(gh stack merge 70 --yes)"; echo "$out"',
    'out="$(2>/dev/null gh stack merge 70 --yes)"',
    """out="$(bash -c 'gh stack merge 70 --yes')\"""",
    "if cd ../other && gh stack merge 70 --yes; then :; fi",
]
READ_ONLY = [
    "gh stack view --json",
    "gh stack checkout 70",
    "gh stack merge --help",
    "gh stack merge --help 2>&1 | sed -n 25,50p",
    "gh stack merge 70 -h",
    "gh stack --help",
]


@pytest.mark.parametrize("command", UNREADABLE)
def test_a_stack_merge_the_guard_cannot_name_is_refused_on_the_mac_and_a_host(team: Team, command: str) -> None:
    assert team.refusal(command) is not None
    assert team.reads == []
    assert team.refusal(command, on_host=True) is not None


@pytest.mark.parametrize("command", READ_ONLY)
def test_read_only_stack_commands_pass(team: Team, command: str) -> None:
    assert team.refusal(command) is None
    assert team.refusal(command, on_host=True) is None


def test_a_commit_message_that_mentions_a_stack_merge_passes(team: Team) -> None:
    assert team.refusal("git commit -m \"$(cat <<'EOF'\nLands it with gh stack merge 70\nEOF\n)\"") is None


def test_help_hides_no_push_after_it_on_a_host(team: Team) -> None:
    command = "gh stack merge --help; python3 -c \"import os; os.system('git push origin main')\""
    assert team.refusal(command, on_host=True) is not None


def test_no_number_says_how_to_name_the_stack(team: Team) -> None:
    refusal = team.refusal("gh stack merge --yes")
    assert refusal is not None and "`cd <checkout> && gh stack merge <number> --squash --yes`" in refusal


def test_a_host_starts_the_guard_for_a_stack_merge_and_gets_the_same_answer(team: Team) -> None:
    command = f"gh stack merge {STACK} --squash --yes"
    assert may_need_guard(list_guard_globs(), command)
    assert team.refusal(command, on_host=True) is None
    team.update(12, "held_at = 5, held_why = 'risky'")
    assert "held for the owner's review" in str(team.refusal(command, on_host=True))


def test_a_stack_onto_a_backport_branch_is_checked_as_a_backport_all_the_way_up(
    team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    team.base = "release/1"
    asked: list[tuple[int, str | None]] = []

    def order_block(_c: object, _g: object, _r: str, number: int, _d: float, onto: str | None = None) -> str:
        asked.append((number, onto))
        return "its original is not merged"

    monkeypatch.setattr("bridge.backport.find_queued_backport_order_block", order_block)
    config = replace(CONFIG, backport_bases=("release/*",), backports_after_main=True)
    targets, _ = map_stack_targets_to_pr_targets(
        map_command_to_targets("gh stack merge 12", str(team.web)), time.monotonic() + 1
    )
    blocks = find_merge_blocks(team.conn, config, targets, time.time_ns() // 1_000_000)
    assert [b.waits for b in blocks] == [("its original is not merged",)] * 2
    assert asked == [(11, "release/1"), (12, "release/1")]
    plain = map_command_to_targets("gh pr merge 99", str(team.web))
    find_merge_blocks(team.conn, config, [*targets, *plain], time.time_ns() // 1_000_000)
    assert asked[2:] == asked[:2], "a plain merge beside it does not lift the check"


@pytest.fixture
def big(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Team:
    return Team(tmp_path, monkeypatch, range(11, 31))


def timed(run: Callable[[], str | None]) -> tuple[str | None, float]:
    start = time.monotonic()
    return run(), time.monotonic() - start


@pytest.mark.real_clock
def test_twenty_prs_of_a_stale_queue_are_read_within_the_budget(big: Team) -> None:
    with transaction(big.conn):
        big.conn.execute("UPDATE review_poll SET ok_at = 1")
    big.delay_s = 0.25
    refusal, took_s = timed(lambda: big.refusal(f"gh stack merge {STACK} --yes"))
    assert refusal is None
    assert big.reads.count("graphql") == 20
    assert took_s < MERGE_CHECK_BUDGET_S / 2, "one after another they take 5 s"


def test_a_budget_that_runs_out_refuses(big: Team, monkeypatch: pytest.MonkeyPatch) -> None:
    with transaction(big.conn):
        big.conn.execute("UPDATE review_poll SET ok_at = 1")
    big.delay_s = 0.1
    monkeypatch.setattr("bridge.hooks.MERGE_CHECK_BUDGET_S", 0.05)
    assert "could not be read from GitHub" in str(big.refusal(f"gh stack merge {STACK} --yes"))
    monkeypatch.setattr("bridge.hooks.MERGE_CHECK_BUDGET_S", 0.35)
    late = str(big.refusal(f"gh stack merge {STACK} --yes"))
    assert "Acme/Web#30 cannot be checked for merging: GitHub could not be read (out of time" in late


def test_twenty_refused_prs_make_a_short_message(big: Team) -> None:
    with transaction(big.conn):
        big.conn.execute("UPDATE review_prs SET held_at = 5, held_why = 'risky'")
        big.conn.execute("UPDATE review_prs SET held_at = NULL, handed_over_at = 5, handed_over_to = 'Mira' "
                         "WHERE number = 20")  # fmt: skip
    lines = str(big.refusal(f"gh stack merge {STACK} --yes")).splitlines()
    merge_lines = [line for line in lines if "not mergeable yet" in line]
    assert len(merge_lines) == 2 and "Acme/Web#11, Acme/Web#12" in merge_lines[0]
    assert "\n".join(lines).count("a PR merges once") == 1
