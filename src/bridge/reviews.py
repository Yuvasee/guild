import json
import random
import sqlite3
import time
import traceback
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from bridge.backport import BackportVerdict, check_backport, is_backport_base
from bridge.board import (
    Recipient,
)
from bridge.config import Config
from bridge.db import transaction
from bridge.enrich import PrStatus, fetch_prs
from bridge.errlog import log_error, log_slow
from bridge.guard import (
    GITHUB_STALE_S,
)
from bridge.review_classify import (
    classify_pending_comments,
    log_unclassified_comments,
    prune_marks,
    store_comments,
)
from bridge.review_github import (
    UNKNOWN_DIFF,
    ChecksRunning,
    DocDiff,
    GitHubError,
    KnownHeads,
    OpenPr,
    ReviewThreads,
    RoundOver,
    add_label,
    bound_gh_round,
    fetch_ci_blocked_by,
    fetch_comments,
    fetch_doc_diff,
    fetch_open_prs,
    fetch_pr_states,
    fetch_review_threads,
)
from bridge.review_hand_over import tell_quiet_hand_overs
from bridge.review_marks import convert_reviews_to_text
from bridge.review_merge import (
    is_mergeable_but_for_ci,
    store_merge_blocks,
)
from bridge.review_notices import (
    record_stack_parent_merges,
    take_comment_wakes,
    tell_aged_drafts,
    tell_bot_round_cap,
    tell_bot_waits,
    tell_issue_missing,
    tell_open_gates,
    tell_overlaps,
    tell_ready_to_merge,
    tell_review_waits,
    tell_stack_parent_merged,
    tell_stale_drafts,
    tell_stale_list,
)
from bridge.review_owner import record_tab_parents
from bridge.review_queue import (
    map_row_to_backport_key,
)
from bridge.review_stacks import (
    map_prs_to_dependencies,
    store_dependencies,
)
from bridge.review_worktree import (
    map_doc_to_diff_key,
    map_row_to_doc_heads,
)

ROUND_LIMIT_S = GITHUB_STALE_S
"""Past it the round's PR list is older than auto-merge accepts, so more reads in it serve nothing the next round's
would not."""
SLOW_ROUND_S = 120
"""Rounds start GITHUB_EVERY_S apart after the last one ends; one this long more than doubles how old the queue gets."""
BACKPORT_CHECK_BUDGET_S = 20.0
BACKPORT_CHECKS_PER_POLL = 2
"""Checks run serially before comments and wakes, so a round waits at most this many budgets for them."""
CI_REREADS_PER_POLL = 5
BACKPORT_RECHECK_MS = 15 * 60_000
"""A refused check runs again this often on the same head: a named PR may merge meanwhile."""
LOC_RULE = 1
"""Raised when what counts as a line changes, so cached counts are made again."""


def store_open_prs(conn: sqlite3.Connection, prs: list[OpenPr], now: int) -> None:
    for pr in prs:
        conn.execute(
            """
            INSERT INTO review_prs (ref, repo, number, title, url, draft, head, head_oid, base, stack_parent, loc,
                                    checks, requested, approved_by, changes_requested_by, bot_approved, others_reviewed,
                                    merge_state, in_merge_queue, commit_oids, updated_at, first_seen_at, fetched_at,
                                    threads_key, loc_rule, body_reviews, depends_on, usage_missing,
                                    bot_cleared, must_merge, persist_sandbox, issue_missing, files,
                                    related_prs, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?)
            ON CONFLICT (ref) DO UPDATE SET
                title = excluded.title, url = excluded.url, draft = excluded.draft, head = excluded.head,
                head_oid = excluded.head_oid, base = excluded.base, stack_parent = excluded.stack_parent,
                loc = excluded.loc, loc_rule = excluded.loc_rule, checks = excluded.checks,
                requested = excluded.requested, body_reviews = excluded.body_reviews, depends_on = excluded.depends_on,
                usage_missing = excluded.usage_missing,
                must_merge = excluded.must_merge, persist_sandbox = excluded.persist_sandbox,
                issue_missing = excluded.issue_missing, files = excluded.files, related_prs = excluded.related_prs,
                created_at = excluded.created_at,
                approved_by = excluded.approved_by, changes_requested_by = excluded.changes_requested_by,
                bot_approved = excluded.bot_approved,
                bot_cleared = excluded.bot_cleared,
                ci_blocked_by = CASE WHEN excluded.checks = 'FAILURE' THEN ci_blocked_by END,
                ci_blocked_for = CASE WHEN excluded.checks = 'FAILURE' THEN ci_blocked_for END,
                others_reviewed = max(coalesce(others_reviewed, 0), excluded.others_reviewed),
                merge_state = excluded.merge_state, in_merge_queue = excluded.in_merge_queue,
                commit_oids = excluded.commit_oids,
                updated_at = excluded.updated_at, fetched_at = excluded.fetched_at,
                closed_at = CASE WHEN handed_over_at IS NOT NULL THEN closed_at END,
                threads_key = excluded.threads_key,
                ready_at = CASE WHEN excluded.draft THEN ready_at END,
                ready_by = CASE WHEN excluded.draft THEN ready_by END,
                draft_asked_at = CASE WHEN excluded.draft THEN draft_asked_at END
            """,
            (
                pr.ref, pr.repo, pr.number, pr.title, pr.url, int(pr.draft), pr.head, pr.head_oid, pr.base,
                pr.stack_parent, pr.loc, pr.checks, pr.requested, json.dumps(pr.approved_by),
                json.dumps(pr.changes_requested_by), int(pr.bot_approved), int(pr.others_reviewed),
                pr.merge_state, int(pr.in_merge_queue), json.dumps(pr.commit_oids), pr.updated_at, now, now,
                map_pr_to_threads_key(pr), LOC_RULE, convert_reviews_to_text(pr.body_reviews), pr.depends_on,
                pr.usage_missing, int(pr.bot_cleared), json.dumps(pr.must_merge),
                int(pr.persist_sandbox), int(pr.issue_missing), json.dumps(pr.files), json.dumps(pr.related_prs),
                pr.created_at or None,
            ),
        )  # fmt: skip
        if not pr.open_threads:
            store_review_threads(conn, pr.ref, map_pr_to_threads_key(pr), ReviewThreads(0, ()))
        # Every commit, not only the head: two fixes between polls are two rounds.
        conn.executemany(
            "INSERT OR IGNORE INTO review_heads (ref, oid, committed_at) VALUES (?, ?, ?)",
            [(pr.ref, oid, at) for oid, at in pr.commits],
        )
    conn.execute(
        """
        INSERT INTO review_poll (id, ok_at) VALUES (1, ?)
        ON CONFLICT (id) DO UPDATE SET ok_at = excluded.ok_at, error = NULL, error_at = NULL
        """,
        (now,),
    )


def read_dependency_states(prs: list[OpenPr]) -> dict[str, str | None]:
    """The state of every PR the open PRs must merge after: open when it is one of them, else as GitHub says."""
    open_refs = {pr.ref.removeprefix("pr:").casefold() for pr in prs}
    named = {ref for pr in prs for ref in pr.must_merge}
    states = fetch_pr_states(sorted(ref for ref in named if ref.casefold() not in open_refs))
    return {**states, **{ref: "OPEN" for ref in named if ref.casefold() in open_refs}}


def record_poll_error(conn: sqlite3.Connection, error: str, now: int) -> None:
    conn.execute(
        """
        INSERT INTO review_poll (id, error, error_at) VALUES (1, ?, ?)
        ON CONFLICT (id) DO UPDATE SET error = excluded.error, error_at = excluded.error_at
        """,
        (error, now),
    )


def read_github_failure(conn: sqlite3.Connection) -> tuple[str, int] | None:
    """The error of the poll's last GitHub read and when it came, while no read has worked since."""
    poll = conn.execute("SELECT ok_at, error, error_at FROM review_poll WHERE id = 1").fetchone()
    if poll is None or poll["error_at"] is None or int(poll["error_at"]) < int(poll["ok_at"] or 0):
        return None
    return str(poll["error"]), int(poll["error_at"])


def list_missing_refs(conn: sqlite3.Connection, prs: list[OpenPr]) -> list[str]:
    seen = {pr.ref for pr in prs}
    return [
        str(r[0])
        for r in conn.execute("SELECT ref FROM review_prs WHERE closed_at IS NULL OR handed_over_at IS NOT NULL")
        if str(r[0]) not in seen
    ]


def mark_closed(conn: sqlite3.Connection, refs: list[str], now: int) -> None:
    conn.executemany(
        "UPDATE review_prs SET closed_at = ?, handed_over_at = NULL "
        "WHERE ref = ? AND (closed_at IS NULL OR handed_over_at IS NOT NULL)",
        [(now, r) for r in refs],
    )


def map_pr_to_threads_key(pr: OpenPr) -> str:
    """What changes when a thread does: a reply moves the PR's time, resolving or reopening one its flag."""
    return f"{pr.updated_at}|{pr.thread_flags}"


def list_refs_with_new_threads(conn: sqlite3.Connection) -> list[tuple[str, str, int, str]]:
    rows = conn.execute(
        """
        SELECT ref, repo, number, threads_key FROM review_prs
        WHERE closed_at IS NULL AND threads_key IS NOT NULL
          AND (threads_key IS NOT threads_read_for OR colleague_threads IS NULL OR bot_threads IS NULL)
        """
    ).fetchall()
    return [(str(r["ref"]), str(r["repo"]), int(r["number"]), str(r["threads_key"])) for r in rows]


def store_review_threads(conn: sqlite3.Connection, ref: str, key: str, threads: ReviewThreads) -> None:
    conn.execute(
        """
        UPDATE review_prs SET open_threads = ?, his_open_threads = ?, his_threads = ?, threads_read_for = ?,
                              colleague_threads = ?, bot_threads = ?
        WHERE ref = ?
        """,
        (
            threads.open,
            len(threads.his),
            json.dumps([asdict(t) for t in threads.his]),
            key,
            json.dumps(threads.colleagues),
            json.dumps([asdict(t) for t in threads.bot_must_fix]),
            ref,
        ),
    )


def list_refs_with_new_activity(conn: sqlite3.Connection) -> list[tuple[str, str, int, str]]:
    """Only PRs GitHub says changed: this job shares the account's API budget with every agent."""
    rows = conn.execute(
        """
        SELECT ref, repo, number, updated_at FROM review_prs
        WHERE (closed_at IS NULL OR handed_over_at IS NOT NULL)
          AND (comments_read_for IS NULL OR comments_read_for != updated_at OR colleague_comments IS NULL)
        """
    ).fetchall()
    return [(str(r["ref"]), str(r["repo"]), int(r["number"]), str(r["updated_at"])) for r in rows]


def load_known_heads(conn: sqlite3.Connection) -> KnownHeads:
    """Counts made under an older rule are made again, even for the same head, and so are heads whose files were
    never read."""
    return {
        (str(r["ref"]), str(r["head_oid"]), str(r["base"])): (int(r["loc"]), tuple(json.loads(str(r["files"]))))
        for r in conn.execute(
            "SELECT ref, head_oid, base, loc, files FROM review_prs WHERE loc_rule = ? AND files IS NOT NULL",
            (LOC_RULE,),
        )
    }


class ReviewNoticesFailed(Exception):
    """Some notice steps raised; the other steps committed their notices, and these wakes still need delivering."""

    def __init__(self, wakes: list[tuple[int, Recipient]], error: str) -> None:
        super().__init__(error)
        self.wakes = wakes


def poll_review_queue(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    tree: dict[str, Any] | None,
    scanned_from: int | None,
    after_store: Callable[[sqlite3.Connection], None] | None = None,
) -> list[tuple[int, Recipient]]:
    """One round of the background job. GitHub is read with no transaction open; returns the wakes to deliver.
    after_store runs once the round's PRs are stored and before any notice is routed, with no transaction open."""
    started = time.monotonic()
    bot_rounds: dict[str, int] = {}
    with bound_gh_round(ROUND_LIMIT_S) as gh_round:
        try:
            read_github(conn, config, now, after_store, bot_rounds)
        except RoundOver:
            # What was read is stored; what was not is still due, so the next round reads it.
            error = (
                f"the review poll round ran past {ROUND_LIMIT_S // 60} min and stopped after {gh_round.calls} gh calls "
                f"({gh_round.failed} failed); the next round starts over"
            )
            print(error, flush=True)
            with transaction(conn):
                record_poll_error(conn, error, now)
    # One transaction per step: under load the whole round held the lock up to 34 s, past every hook's wait.
    with transaction(conn):
        record_tab_parents(conn, tree)
    if scanned_from is not None:
        with transaction(conn):
            classify_pending_comments(conn, config, scanned_from)
            prune_marks(conn, now)
    with transaction(conn):
        log_unclassified_comments(conn, now, scanned_from)
    with transaction(conn):
        store_merge_blocks(conn, config)
    wakes: list[tuple[int, Recipient]] = []
    step_errors: list[str] = []
    for name, tell in (
        ("take_comment_wakes", lambda: take_comment_wakes(conn, config, now)),
        ("tell_ready_to_merge", lambda: tell_ready_to_merge(conn, config, now)),
        ("tell_review_waits", lambda: tell_review_waits(conn, config, now)),
        ("tell_open_gates", lambda: tell_open_gates(conn, config, now)),
        ("tell_stale_list", lambda: tell_stale_list(conn, config, now)),
        ("tell_stale_drafts", lambda: tell_stale_drafts(conn, config, now)),
        ("tell_aged_drafts", lambda: tell_aged_drafts(conn, config, now)),
        ("tell_quiet_hand_overs", lambda: tell_quiet_hand_overs(conn, config, now)),
        ("tell_bot_waits", lambda: tell_bot_waits(conn, config, now)),
        ("tell_issue_missing", lambda: tell_issue_missing(conn, config, now)),
        ("tell_overlaps", lambda: tell_overlaps(conn, config, now)),
        ("tell_stack_parent_merged", lambda: tell_stack_parent_merged(conn, config, now)),
        ("tell_bot_round_cap", lambda: tell_bot_round_cap(conn, config, bot_rounds, now)),
    ):
        # The steps before this one have committed their notices, and only the wakes returned get them typed in.
        try:
            with transaction(conn):
                wakes += tell()
        except Exception as exc:
            log_error(f"review notices {name}", traceback.format_exc())
            step_errors.append(f"{name}: {exc}")
    took = time.monotonic() - started
    if took >= SLOW_ROUND_S:
        log_slow("review poll", f"round took {took:.0f} s: {gh_round.calls} gh calls, {gh_round.failed} failed")
    if step_errors:
        raise ReviewNoticesFailed(wakes, "; ".join(step_errors))
    return wakes


def read_github(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    after_store: Callable[[sqlite3.Connection], None] | None,
    bot_rounds: dict[str, int],
) -> None:
    """bot_rounds is filled once the open PRs are read, so a round stopped later still has them."""
    try:
        prs = fetch_open_prs(config, load_known_heads(conn))
    except GitHubError as exc:
        with transaction(conn):
            record_poll_error(conn, str(exc), now)
        prs = None
    if prs is not None:
        excluded = {r.casefold() for r in config.review_excluded_repos}
        prs = [pr for pr in prs if pr.repo.casefold() not in excluded]
        if excluded:
            with transaction(conn):
                drop_excluded_repos(conn, excluded)
        missing = list_missing_refs(conn, prs)
        gone = {
            ref: status.state
            for ref, status in (fetch_prs(missing) if missing else {}).items()
            if isinstance(status, PrStatus) and status.state != "OPEN"
        }
        states = read_dependency_states(prs)
        bot_rounds.update({pr.ref: pr.bot_rounds for pr in prs})
        with transaction(conn):
            stacked_before = dict(
                conn.execute("SELECT ref, stack_parent FROM review_prs WHERE closed_at IS NULL").fetchall()
            )
            store_open_prs(conn, prs, now)
            mark_closed(conn, list(gone), now)
            if config.stack_parent_merged_notice:
                merged = [ref for ref, state in gone.items() if state == "MERGED"]
                record_stack_parent_merges(conn, merged, stacked_before, now)
            waived = {
                str(r["ref"])
                for r in conn.execute(
                    "SELECT ref FROM review_prs WHERE closed_at IS NULL AND approval_waived_at IS NOT NULL"
                )
            }
            store_dependencies(conn, map_prs_to_dependencies(prs, states, config.backport_bases, waived))
        if after_store is not None:
            after_store(conn)
        for pr in list_prs_to_label(conn, config, prs):
            add_owner_label(config, pr.repo, pr.number)
    for ref, repo, number, key in list_backports_to_check(conn, config, now)[:BACKPORT_CHECKS_PER_POLL]:
        verdict = check_backport(repo, number, config.backport_bases, time.monotonic() + BACKPORT_CHECK_BUDGET_S)
        with transaction(conn):
            store_backport_check(conn, ref, key, verdict, now)
    for ref, repo, number, updated_at in shuffle(list_refs_with_new_activity(conn)):
        try:
            comments = fetch_comments(repo, number)
        except GitHubError as exc:
            print(f"review comments of {ref} failed: {exc}", flush=True)
            continue
        with transaction(conn):
            store_comments(conn, config, ref, updated_at, comments, now)
    for ref, repo, number, key in shuffle(list_refs_with_new_threads(conn)):
        try:
            threads = fetch_review_threads(config, repo, number)
        except GitHubError as exc:
            print(f"review threads of {ref} failed: {exc}", flush=True)
            continue
        with transaction(conn):
            store_review_threads(conn, ref, key, threads)
    for ref, repo, head in shuffle(list_ci_blocks_to_check(conn)):
        try:
            blocked_by = fetch_ci_blocked_by(repo, head)
        except ChecksRunning:
            with transaction(conn):
                forget_ci_blocked_by(conn, ref)
            continue
        except GitHubError as exc:
            print(f"review CI checks of {ref} failed: {exc}", flush=True)
            continue
        with transaction(conn):
            store_ci_blocked_by(conn, ref, head, blocked_by)
    for ref, repo, doc_commit, head in shuffle(list_docs_to_compare(conn)):
        try:
            diff = fetch_doc_diff(repo, doc_commit, head, int(ref.rpartition("#")[2]))
        except GitHubError as exc:
            # Recorded as unknown, so a commit GitHub no longer has is not asked for each poll: the doc reads as behind.
            print(f"review doc compare of {ref} failed: {exc}", flush=True)
            diff = UNKNOWN_DIFF
        with transaction(conn):
            store_doc_diff(conn, ref, map_doc_to_diff_key(doc_commit, head), diff)


def shuffle[T](items: list[T]) -> list[T]:
    """A round stopped at ROUND_LIMIT_S reaches other PRs next time, so a few whose reads always hang hold back none."""
    return random.sample(items, len(items))


def list_prs_to_label(conn: sqlite3.Connection, config: Config, prs: list[OpenPr]) -> list[OpenPr]:
    """Open PRs the owner published that GitHub shows without the owner's label: those published before it was set,
    and those whose labelling at Publish failed."""
    label = config.review_owner_label.casefold()
    if not label:
        return []
    published = {
        str(r[0])
        for r in conn.execute("SELECT ref FROM review_prs WHERE closed_at IS NULL AND reviewed_at IS NOT NULL")
    }
    return [pr for pr in prs if pr.ref in published and label not in (n.casefold() for n in pr.labels)]


def add_owner_label(config: Config, repo: str, number: int) -> None:
    """A failure waits for the next poll, which finds the label still missing."""
    try:
        add_label(repo, number, config.review_owner_label)
    except GitHubError as exc:
        print(f"owner label on {repo}#{number} failed: {exc}", flush=True)


def list_docs_to_compare(conn: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
    """(ref, repo, doc commit, head) of open PRs whose doc names another commit than the head and has no compare for
    the two yet."""
    found: list[tuple[str, str, str, str]] = []
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL AND doc_file IS NOT NULL").fetchall():
        at, current = map_row_to_doc_heads(row)
        head = str(row["head_oid"])
        if at and not current and row["doc_diff_for"] != map_doc_to_diff_key(at, head):
            found.append((str(row["ref"]), str(row["repo"]), at, head))
    return found


def store_doc_diff(conn: sqlite3.Connection, ref: str, key: str, diff: DocDiff) -> None:
    conn.execute(
        """
        UPDATE review_prs SET doc_diff_for = ?, doc_diff_commits = ?, doc_diff_lines = ?, doc_diff_cosmetic = ?
        WHERE ref = ?
        """,
        (key, diff.commits, diff.lines, int(diff.cosmetic), ref),
    )


def drop_excluded_repos(conn: sqlite3.Connection, excluded: set[str]) -> None:
    """Rows of a repo taken out of the queue go silently: dropping them is not the PR closing."""
    for row in conn.execute("SELECT ref, repo FROM review_prs").fetchall():
        if str(row["repo"]).casefold() in excluded:
            conn.execute("DELETE FROM review_prs WHERE ref = ?", (row["ref"],))


def list_backports_to_check(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[str, str, int, str]]:
    """(ref, repo, number, check key) of open backports whose diff check is for another head or base, or refused a
    while ago; never checked first, then the oldest check."""
    if not config.backport_bases:
        return []
    return [
        (str(r["ref"]), str(r["repo"]), int(r["number"]), map_row_to_backport_key(r))
        for r in conn.execute(
            """
            SELECT ref, repo, number, head_oid, base, backport_key, backport_waived, backport_at FROM review_prs
            WHERE closed_at IS NULL ORDER BY backport_at IS NOT NULL, backport_at
            """
        )
        if is_backport_base(config.backport_bases, str(r["base"]))
        and (
            r["backport_key"] != map_row_to_backport_key(r)
            or (not r["backport_waived"] and int(r["backport_at"] or 0) <= now - BACKPORT_RECHECK_MS)
        )
    ]


def store_backport_check(
    conn: sqlite3.Connection, ref: str, key: str, verdict: BackportVerdict | None, now: int
) -> None:
    conn.execute(
        """
        UPDATE review_prs SET backport_key = ?, backport_waived = ?, backport_reason = ?, backport_at = ?
        WHERE ref = ?
        """,
        (key, bool(verdict and verdict.waived), verdict.reason if verdict else None, now, ref),
    )


def list_ci_blocks_to_check(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(ref, repo, head) of open PRs with red CI not yet read at this head or showing a reason: a re-run keeps the
    head, and one that fails for real between two polls never shows the rollup change. Each one that would get the
    Merge button is read again every poll, the rest a few at random, as a GitHub billing stop turns every PR red."""
    rows = conn.execute(
        """
        SELECT * FROM review_prs WHERE closed_at IS NULL AND checks = 'FAILURE'
        AND (ci_blocked_for IS NOT head_oid OR ci_blocked_by IS NOT NULL)
        """
    ).fetchall()
    showing = [r for r in rows if r["ci_blocked_for"] == r["head_oid"] and not is_mergeable_but_for_ci(r)]
    reread = random.sample(showing, min(CI_REREADS_PER_POLL, len(showing)))
    return [(str(r["ref"]), str(r["repo"]), str(r["head_oid"])) for r in rows if r not in showing or r in reread]


def forget_ci_blocked_by(conn: sqlite3.Connection, ref: str) -> None:
    """The head is read again next poll."""
    conn.execute("UPDATE review_prs SET ci_blocked_by = NULL, ci_blocked_for = NULL WHERE ref = ?", (ref,))


def store_ci_blocked_by(conn: sqlite3.Connection, ref: str, head_oid: str, blocked_by: str | None) -> None:
    conn.execute(
        "UPDATE review_prs SET ci_blocked_by = ?, ci_blocked_for = ? WHERE ref = ? AND head_oid = ?",
        (blocked_by, head_oid, ref, head_oid),
    )
