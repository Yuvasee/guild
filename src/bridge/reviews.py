import json
import random
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from bridge.backport import BackportVerdict, check_backport, is_backport_base
from bridge.board import (
    BODY_MAX_CHARS,
    SYSTEM_CONVERSATION,
    AddressError,
    Party,
    Recipient,
    resolve_handle,
    send_message,
)
from bridge.config import Config, read_overlay
from bridge.db import transaction
from bridge.enrich import PrStatus, fetch_prs
from bridge.errlog import log_slow
from bridge.feed import REVIEW_QUEUE, resolve_tab
from bridge.guard import (
    GITHUB_STALE_S,
    READY,
)
from bridge.review_classify import (
    _WAKING,  # pyright: ignore[reportPrivateUsage]
    AGENT_PREFIX,
    APPROVED,
    CHANGES_REQUESTED,
    COLLEAGUE,
    HIS,
    HOUR_MS,
    OLD,
    REVIEWER,
    UNCLEAR,
    WAKES_PER_HOUR_MAX,
    classify_pending_comments,
    is_his_account,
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
from bridge.review_marks import convert_reviews_to_text
from bridge.review_merge import (
    is_mergeable_but_for_ci,
    map_row_to_approval_words,
    store_merge_blocks,
)
from bridge.review_owner import Owner, find_lead_above, find_owner, record_tab_parents
from bridge.review_queue import (
    find_bot_blocking_review_at,
    find_bot_wait_since,
    find_review_wait,
    map_row_to_backport_key,
    map_row_to_bot_threads,
    map_rows_to_overlaps,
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
BOT_WAIT_OWNER_MS = 60 * 60 * 1000
BOT_WAIT_ASSISTANT_MS = 2 * 60 * 60 * 1000
BOT_WAIT_OWNER_GRACE_MS = 60 * 60 * 1000
"""The owner's time to answer before the assistant hears of it, so a long wait found at once is not both at once."""
BOT_WAIT_LINKS_MAX = 5
BOT_ROUND_CAP = 3
OVERLAP_KEY = "overlap:"
OVERLAP_PATHS_SHOWN = 3
OVERLAP_NAME_MAX_CHARS = 120
"""A path or title in the overlap notice is cut to this, so the notice stays under the board's message limit."""
BACKPORT_RECHECK_MS = 15 * 60_000
"""A refused check runs again this often on the same head: a named PR may merge meanwhile."""
LOC_RULE = 1
"""Raised when what counts as a line changes, so cached counts are made again."""


@dataclass(frozen=True)
class WakeItem:
    verdict: str
    author: str
    state: str | None
    url: str
    body: str


def store_open_prs(conn: sqlite3.Connection, prs: list[OpenPr], now: int) -> None:
    for pr in prs:
        conn.execute(
            """
            INSERT INTO review_prs (ref, repo, number, title, url, draft, head, head_oid, base, stack_parent, loc,
                                    checks, requested, approved_by, changes_requested_by, bot_approved, others_reviewed,
                                    merge_state, in_merge_queue, commit_oids, updated_at, first_seen_at, fetched_at,
                                    threads_key, loc_rule, body_reviews, depends_on, usage_missing,
                                    bot_cleared, must_merge, persist_sandbox, issue_missing, files,
                                    related_prs)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?)
            ON CONFLICT (ref) DO UPDATE SET
                title = excluded.title, url = excluded.url, draft = excluded.draft, head = excluded.head,
                head_oid = excluded.head_oid, base = excluded.base, stack_parent = excluded.stack_parent,
                loc = excluded.loc, loc_rule = excluded.loc_rule, checks = excluded.checks,
                requested = excluded.requested, body_reviews = excluded.body_reviews, depends_on = excluded.depends_on,
                usage_missing = excluded.usage_missing,
                must_merge = excluded.must_merge, persist_sandbox = excluded.persist_sandbox,
                issue_missing = excluded.issue_missing, files = excluded.files, related_prs = excluded.related_prs,
                approved_by = excluded.approved_by, changes_requested_by = excluded.changes_requested_by,
                bot_approved = excluded.bot_approved,
                bot_cleared = excluded.bot_cleared,
                ci_blocked_by = CASE WHEN excluded.checks = 'FAILURE' THEN ci_blocked_by END,
                ci_blocked_for = CASE WHEN excluded.checks = 'FAILURE' THEN ci_blocked_for END,
                others_reviewed = max(coalesce(others_reviewed, 0), excluded.others_reviewed),
                merge_state = excluded.merge_state, in_merge_queue = excluded.in_merge_queue,
                commit_oids = excluded.commit_oids,
                updated_at = excluded.updated_at, fetched_at = excluded.fetched_at, closed_at = NULL,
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
        str(r[0]) for r in conn.execute("SELECT ref FROM review_prs WHERE closed_at IS NULL") if str(r[0]) not in seen
    ]


def mark_closed(conn: sqlite3.Connection, refs: list[str], now: int) -> None:
    conn.executemany(
        "UPDATE review_prs SET closed_at = ? WHERE ref = ? AND closed_at IS NULL", [(now, r) for r in refs]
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
        WHERE closed_at IS NULL
          AND (comments_read_for IS NULL OR comments_read_for != updated_at OR colleague_comments IS NULL)
        """
    ).fetchall()
    return [(str(r["ref"]), str(r["repo"]), int(r["number"]), str(r["updated_at"])) for r in rows]


def take_comment_wakes(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """New comments and verdicts per PR, in one message to its owner. With no owner they wait for one."""
    sent: list[tuple[int, Recipient]] = []
    marks = ", ".join("?" * len(_WAKING))
    refs = conn.execute(
        f"""
        SELECT DISTINCT c.ref FROM review_comments c JOIN review_prs p ON p.ref = c.ref
        WHERE c.verdict IN ({marks}) AND c.told_at IS NULL AND p.closed_at IS NULL
        """,
        _WAKING,
    ).fetchall()
    for ref_row in refs:
        ref = str(ref_row[0])
        if count_recent_wakes(conn, ref, now) >= WAKES_PER_HOUR_MAX:
            # A review bot answering every push ends here. The owner's and colleagues' words are what this is for, so
            # they wait for the hour to pass and go out in one message; a misread agent reply then wakes at most 3 an
            # hour.
            conn.execute(
                "UPDATE review_comments SET verdict = ?, reason = ? WHERE ref = ? AND verdict = ? AND told_at IS NULL",
                (UNCLEAR, f"more than {WAKES_PER_HOUR_MAX} wakes on this PR in an hour", ref, REVIEWER),
            )
            continue
        pr = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (ref,)).fetchone()
        owner = find_owner(conn, config, ref, str(pr["repo"]), str(pr["head"]))
        if owner is None:
            continue
        rows = conn.execute(
            f"""
            SELECT comment_id, verdict, author, state, body, url FROM review_comments
            WHERE ref = ? AND verdict IN ({marks}) AND told_at IS NULL ORDER BY created_at
            """,
            (ref, *_WAKING),
        ).fetchall()
        approvers = set(json.loads(str(pr["approved_by"] or "[]")))
        withdrawn = [r["comment_id"] for r in rows if r["state"] == APPROVED and r["author"] not in approvers]
        conn.executemany(
            "UPDATE review_comments SET verdict = ?, reason = ? WHERE ref = ? AND comment_id = ?",
            [(OLD, "no longer approved", ref, comment_id) for comment_id in withdrawn],
        )
        rows = [r for r in rows if r["comment_id"] not in withdrawn]
        # The owner's review with no text only wraps comments already in the message, or told before.
        silent = [r for r in rows if r["verdict"] == HIS and r["state"] is not None and not str(r["body"]).strip()]
        conn.executemany(
            "UPDATE review_comments SET told_at = ? WHERE ref = ? AND comment_id = ?",
            [(now, ref, r["comment_id"]) for r in silent],
        )
        rows = [r for r in rows if r not in silent]
        if not rows:
            continue
        items = [
            WakeItem(str(r["verdict"]), str(r["author"] or ""), r["state"], str(r["url"]), str(r["body"])) for r in rows
        ]
        wake = map_items_to_wake(str(pr["url"]), str(pr["title"]), items, config)
        sent.append(tell_owner(conn, owner, wake, now))
        if (lead := find_lead_above(conn, config, owner)) is not None:
            # A worker may hold the PR's claim for a side task, so the lead hears every review too.
            sent.append(tell_owner(conn, lead, f"{wake}\n\n(Also sent to {owner.handle}, which holds this PR.)", now))
        conn.executemany(
            """
            INSERT INTO colleague_calls (ref, comment_id, owner_handle, owner_lead) VALUES (?, ?, ?, ?)
            ON CONFLICT (ref, comment_id) DO UPDATE SET owner_handle = excluded.owner_handle,
                                                        owner_lead = excluded.owner_lead
            """,
            [(ref, r["comment_id"], owner.handle, owner.lead) for r in rows if r["verdict"] == COLLEAGUE],
        )
        conn.executemany(
            "UPDATE review_comments SET told_at = ? WHERE ref = ? AND comment_id = ?",
            [(now, ref, r["comment_id"]) for r in rows],
        )
    return [*sent, *ask_owners_about_unplaced(conn, config, now)]


def count_recent_wakes(conn: sqlite3.Connection, ref: str, now: int) -> int:
    return int(
        conn.execute(
            """
            SELECT count(DISTINCT told_at) FROM review_comments
            WHERE ref = ? AND told_at > ? AND quiet IS NULL
              AND NOT (verdict = ? AND state IS NOT NULL AND trim(body) = '')
            """,
            (ref, now - HOUR_MS, HIS),
        ).fetchone()[0]
    )


def ask_owners_about_unplaced(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """What bridge cannot place under the owner's account is not shown to them: its owner looks, once per comment."""
    sent: list[tuple[int, Recipient]] = []
    rows = conn.execute(
        """
        SELECT c.ref, c.comment_id, c.author, c.body, c.url FROM review_comments c JOIN review_prs p ON p.ref = c.ref
        WHERE c.verdict = ? AND c.owner_asked_at IS NULL AND p.closed_at IS NULL ORDER BY c.created_at
        """,
        (UNCLEAR,),
    ).fetchall()
    by_ref: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if row["author"] is None or is_his_account(config, str(row["author"])):
            by_ref.setdefault(str(row["ref"]), []).append(row)
    for ref, comments in by_ref.items():
        pr = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (ref,)).fetchone()
        owner = find_owner(conn, config, ref, str(pr["repo"]), str(pr["head"]))
        if owner is None:
            continue
        head = (
            f"On {pr['url']} ({pr['title']}) bridge cannot tell whether these comments under {config.owner_name}'s "
            f"account are {config.owner_name}'s or an agent's, so {config.owner_name} does not see them. Check each: "
            f"if it is {config.owner_name}'s, act on it; if a session of ours wrote it, nothing to do."
        )
        items = [WakeItem(HIS, "", None, str(c["url"]), str(c["body"])) for c in comments]
        sent.append(tell_owner(conn, owner, map_items_to_text(head, str(pr["url"]), items), now))
        conn.executemany(
            "UPDATE review_comments SET owner_asked_at = ? WHERE ref = ? AND comment_id = ?",
            [(now, ref, c["comment_id"]) for c in comments],
        )
    return sent


def map_items_to_wake(url: str, title: str, items: list[WakeItem], config: Config) -> str:
    others = [i for i in items if i.verdict != HIS]
    approvers = sorted({i.author for i in others if i.state == APPROVED})
    requesters = sorted({_map_item_to_name(i) for i in others if i.state == CHANGES_REQUESTED})
    commenters = sorted({_map_item_to_name(i) for i in others if i.state not in (APPROVED, CHANGES_REQUESTED)})
    bot_words = any(i.verdict == REVIEWER and i.state != APPROVED for i in others)
    colleague_words = [i for i in others if i.verdict == COLLEAGUE and (i.state != APPROVED or i.body.strip())]
    colleague_requesters = sorted({i.author for i in colleague_words if i.state == CHANGES_REQUESTED})
    lines = [f"New on {url} ({title}):"]
    if any(i.verdict == HIS for i in items):
        lines.append(
            f"{config.owner_name_at_start} commented. Read it, fix what it asks and push; bridge shows the fixes on "
            f"{config.owner_name}'s queue."
        )
    if requesters:
        lines.append(f"{', '.join(requesters)} requested changes.")
    if commenters:
        lines.append(f"{', '.join(commenters)} commented.")
    if bot_words:
        lines.append(
            "Fix what this PR introduced, defer the rest with a reason in a reply, and ask "
            f"{config.owner_name} only for decisions."
        )
    if colleague_words:
        lines.append(map_config_to_colleague_rule(config))
    if colleague_requesters:
        lines.append(
            f"{', '.join(colleague_requesters)} requested changes: substantive, so reply and push for it are held "
            f"until {config.owner_name} chooses."
        )
    if approvers:
        rule = read_overlay(config, "merge-rule", "the merge rule")
        lines.append(f"{', '.join(approvers)} approved: apply {rule}.")
    lines.append(
        f"Each comment or description body you post on GitHub starts with '{AGENT_PREFIX}' (a title never does). "
        "Run gh in plain sight in a Bash command, not "
        f"from a script, so bridge can tell your words from {config.owner_name}'s."
    )
    return map_items_to_text(" ".join(lines), url, items)


def map_config_to_colleague_rule(config: Config) -> str:
    owner, start = config.owner_name, config.owner_name_at_start
    return (
        f"{start} decides what we say to colleagues. Each colleague comment is yours to call: a small one (a typo, a "
        'rename, a factual question) you handle, then run `guild comment small <link> "what you did"`. A substantive '
        "one (a design change, changes requested, anything you would decline or argue with, anything that grows "
        f"scope; unsure = substantive) gets no reply and no push until {owner} chooses: run "
        f'`guild comment draft <link> --reply-file <path> --plan "…"`. {start} sees the comment, your draft and plan, '
        "and picks Send as is, Edit or I'll answer myself; bridge posts the reply after that and tells you. A draft "
        "says what happens to the PR (merge, keep, close), not only the facts. The page "
        f"shows {owner} each call."
    )


def map_items_to_text(head: str, url: str, items: list[WakeItem]) -> str:
    """Fits one message: as many links as fit, the rest counted, and each shown text gets an equal share of what is
    left. A message too long to send would fail every poll's wakes."""
    more = f"\n\n…and {len(items)} more on {url}"
    budget = BODY_MAX_CHARS - len(head) - len(more) - 2
    shown: list[tuple[str, WakeItem]] = []
    for item in items:
        label = item.url if item.verdict == HIS else f"{_map_item_to_name(item)}: {item.url}"
        if sum(len(lbl) + 7 for lbl, _ in shown) + len(label) + 7 > budget:
            break
        shown.append((label, item))
    share = max((budget - sum(len(lbl) + 7 for lbl, _ in shown)) // max(len(shown), 1), 0)
    blocks = [f"{label}\n{item.body[:share]}" + ("…" if len(item.body) > share else "") for label, item in shown]
    hidden = len(items) - len(shown)
    return f"{head}\n\n" + "\n\n".join(blocks) + (f"\n\n…and {hidden} more on {url}" if hidden else "")


def _map_item_to_name(item: WakeItem) -> str:
    return f"{item.author} (review bot)" if item.verdict == REVIEWER else item.author


def tell_owner(conn: sqlite3.Connection, owner: Owner, text: str, now: int) -> tuple[int, Recipient]:
    recipient = resolve_tab(conn, owner.conversation_id, owner.handle)
    result = send_message(conn, Party(SYSTEM_CONVERSATION, "bridge"), [recipient], "info", text, now)
    conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (REVIEW_QUEUE, result.message_id))
    return result.message_id, recipient


def send_to_handle(conn: sqlite3.Connection, handle: str, text: str, now: int) -> tuple[int, Recipient]:
    recipient = resolve_handle(conn, handle)
    result = send_message(conn, Party(SYSTEM_CONVERSATION, "bridge"), [recipient], "info", text, now)
    conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (REVIEW_QUEUE, result.message_id))
    return result.message_id, recipient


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
    with transaction(conn):
        record_tab_parents(conn, tree)
        if scanned_from is not None:
            classify_pending_comments(conn, config, scanned_from)
            prune_marks(conn, now)
        log_unclassified_comments(conn, now, scanned_from)
        store_merge_blocks(conn, config)
        wakes = [
            *take_comment_wakes(conn, config, now),
            *tell_ready_to_merge(conn, config, now),
            *tell_review_waits(conn, config, now),
            *tell_bot_waits(conn, config, now),
            *tell_issue_missing(conn, config, now),
            *tell_overlaps(conn, config, now),
            *tell_bot_round_cap(conn, config, bot_rounds, now),
        ]
    took = time.monotonic() - started
    if took >= SLOW_ROUND_S:
        log_slow("review poll", f"round took {took:.0f} s: {gh_round.calls} gh calls, {gh_round.failed} failed")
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
        gone = [
            ref
            for ref, status in (fetch_prs(missing) if missing else {}).items()
            if isinstance(status, PrStatus) and status.state != "OPEN"
        ]
        states = read_dependency_states(prs)
        bot_rounds.update({pr.ref: pr.bot_rounds for pr in prs})
        with transaction(conn):
            store_open_prs(conn, prs, now)
            mark_closed(conn, gone, now)
            store_dependencies(conn, map_prs_to_dependencies(prs, states, config.backport_bases))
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


def tell_ready_to_merge(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Once per PR, its owner is told it may merge; with no owner it waits for one."""
    sent: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        "SELECT * FROM review_prs WHERE closed_at IS NULL AND merge_path = ? AND merge_told_at IS NULL", (READY,)
    ).fetchall():
        owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        ready = read_overlay(config, "ready-to-merge", "ready to merge")
        read_at = time.strftime("%H:%M UTC", time.gmtime(int(row["fetched_at"]) / 1000))
        text = (
            f"{row['url']} ({row['title']}) is {ready}: {map_row_to_approval_words(row, config)}, CI green or none, "
            f"no conflicts (GitHub's merge state {row['merge_state']} as read at {read_at}), and no comment of "
            f"{config.owner_name}'s open. Merge it once you judge it safe: "
            f"gh pr merge {row['url']}. Deploys still need {config.owner_name}."
        )
        sent.append(tell_owner(conn, owner, text, now))
        conn.execute("UPDATE review_prs SET merge_told_at = ? WHERE ref = ?", (now, row["ref"]))
    return sent


def tell_review_waits(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Its owner is told once per set of reasons it can fix that keep a PR out of the owner's review order, whatever
    the head and whatever clears by itself; once the PR is clear they are forgotten, so the next one is told. With no
    owner it waits for one."""
    sent: list[tuple[int, Recipient]] = []
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall():
        wait = find_review_wait(conn, config, row)
        if wait is None and row["review_wait_told"] is not None:
            conn.execute("UPDATE review_prs SET review_wait_told = NULL WHERE ref = ?", (row["ref"],))
        if wait is None or not wait.to_fix or wait.to_fix == row["review_wait_told"]:
            continue
        owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        text = (
            f"{row['url']} ({row['title']}) is not in {config.owner_name}'s review order: {wait.reason}. Clear it and "
            "it gets a place."
        )
        sent.append(tell_owner(conn, owner, text, now))
        conn.execute("UPDATE review_prs SET review_wait_told = ? WHERE ref = ?", (wait.to_fix, row["ref"]))
    return sent


def tell_bot_waits(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """The review bot blocking an open PR with no word from our account: its owner is told after an hour, and the
    assistant after two once the owner had one of them, or had none. Each once until nothing of the bot's waits."""
    sent: list[tuple[int, Recipient]] = []
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall():
        ref = str(row["ref"])
        owner_key, assistant_key = f"bot-wait:{ref}:owner", f"bot-wait:{ref}:assistant"
        since = None if row["draft"] else find_bot_wait_since(conn, config, row)
        if since is None:
            conn.execute("DELETE FROM signal_posts WHERE key IN (?, ?)", (owner_key, assistant_key))
            continue
        if now - since < BOT_WAIT_OWNER_MS:
            continue
        what = describe_bot_wait(conn, config, row)
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        told = conn.execute("SELECT posted_at FROM signal_posts WHERE key = ?", (owner_key,)).fetchone()
        if owner is not None and told is None:
            text = (
                f"{row['url']} ({row['title']}): {what} has had no answer from our side for over an hour. Fix it and "
                "push, or reply on each thread why not."
            )
            message_id, recipient = tell_owner(conn, owner, text, now)
            sent.append((message_id, recipient))
            record_signal_post(conn, owner_key, message_id, now)
            continue
        owner_waited = told is not None and now - int(told["posted_at"]) >= BOT_WAIT_OWNER_GRACE_MS
        if now - since < BOT_WAIT_ASSISTANT_MS or not (owner is None or owner_waited):
            continue
        if conn.execute("SELECT 1 FROM signal_posts WHERE key = ?", (assistant_key,)).fetchone():
            continue
        whose = (
            f"its owner {owner.handle} was told {round((now - int(told['posted_at'])) / 3_600_000)} h ago"
            if owner is not None and told is not None
            else "no session owns it"
        )
        hours = BOT_WAIT_ASSISTANT_MS // 3_600_000
        text = f"{row['url']} ({row['title']}): {what} has had no answer from our side for over {hours} hours; {whose}."
        try:
            message_id, recipient = send_to_handle(conn, config.assistant_handle, text, now)
        except AddressError as exc:
            print(f"review bot wait: nobody to tell about {ref}: {exc}", flush=True)
            continue
        sent.append((message_id, recipient))
        record_signal_post(conn, assistant_key, message_id, now)
    return sent


def tell_issue_missing(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """An open PR whose branch, title and body name no issue: its owner is told once per head. With no owner it waits
    for one; once the PR names an issue the marks are forgotten."""
    sent: list[tuple[int, Recipient]] = []
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall():
        ref = str(row["ref"])
        prefix = f"no-issue:{ref}:"
        key = f"{prefix}{row['head_oid']}"
        if not row["issue_missing"]:
            conn.execute("DELETE FROM signal_posts WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))
            continue
        if conn.execute("SELECT 1 FROM signal_posts WHERE key = ?", (key,)).fetchone():
            continue
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        example = f"{config.issue_prefixes[0]}-N" if config.issue_prefixes else "KEY-N"
        text = (
            f"{row['url']} ({row['title']}) names no Linear issue; its CI needs one: `guild linear search|create`, "
            f"then add 'Fixes {example}' to the body."
        )
        message_id, recipient = tell_owner(conn, owner, text, now)
        sent.append((message_id, recipient))
        record_signal_post(conn, key, message_id, now)
    return sent


def tell_overlaps(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Two open PRs changing the same files: the owner of each is told once per pair, in one message when one owns
    both. A PR with no owner yet waits for one; a pair that no longer overlaps is forgotten."""
    rows = conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall()
    by_ref = {str(r["ref"]): r for r in rows}
    overlaps = map_rows_to_overlaps(rows, config)
    keys = {f"{OVERLAP_KEY}{a}|{b}|{ref}": ((a, b), ref) for a, b in overlaps for ref in (a, b)}
    told = {
        str(r[0])
        for r in conn.execute(
            "SELECT key FROM signal_posts WHERE substr(key, 1, ?) = ?", (len(OVERLAP_KEY), OVERLAP_KEY)
        )
    }
    conn.executemany("DELETE FROM signal_posts WHERE key = ?", [(key,) for key in told - keys.keys()])
    due: dict[tuple[tuple[str, str], str, str], tuple[Owner, list[str]]] = {}
    for key, (pair, ref) in keys.items():
        if key in told:
            continue
        row = by_ref[ref]
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        if owner is not None:
            due.setdefault((pair, owner.handle, owner.conversation_id), (owner, []))[1].append(key)
    sent: list[tuple[int, Recipient]] = []
    for (pair, _, _), (owner, pair_keys) in due.items():
        message_id, recipient = tell_owner(
            conn, owner, map_overlap_to_text(by_ref[pair[0]], by_ref[pair[1]], overlaps[pair]), now
        )
        sent.append((message_id, recipient))
        for key in pair_keys:
            record_signal_post(conn, key, message_id, now)
    return sent


def map_overlap_to_text(a: sqlite3.Row, b: sqlite3.Row, paths: tuple[str, ...]) -> str:
    shown = ", ".join(_cut_path(path) for path in paths[:OVERLAP_PATHS_SHOWN])
    more = f", +{len(paths) - OVERLAP_PATHS_SHOWN} more" if len(paths) > OVERLAP_PATHS_SHOWN else ""
    return (
        f"{a['url']} ({_cut_title(str(a['title']))}) and {b['url']} "
        f"({_cut_title(str(b['title']))}) change the same files ({shown}{more}): stack one on "
        "the other, or say why they are independent; each body needs a line "
        "'Related: #N — stacked | independent because …'."
    )


def _cut_path(path: str) -> str:
    return path if len(path) <= OVERLAP_NAME_MAX_CHARS else "…" + path[1 - OVERLAP_NAME_MAX_CHARS :]


def _cut_title(title: str) -> str:
    return title if len(title) <= OVERLAP_NAME_MAX_CHARS else title[: OVERLAP_NAME_MAX_CHARS - 1] + "…"


def tell_bot_round_cap(
    conn: sqlite3.Connection, config: Config, bot_rounds: dict[str, int], now: int
) -> list[tuple[int, Recipient]]:
    """From the review bot's third round on, each PR's owner hears once per PR that only defects the PR made get code:
    one message per owner per poll, listing every PR of theirs newly there."""
    due: dict[tuple[str, str], tuple[Owner, list[tuple[str, str]]]] = {}
    for ref, rounds in bot_rounds.items():
        if (
            rounds < BOT_ROUND_CAP
            or conn.execute("SELECT 1 FROM signal_posts WHERE key = ?", (f"bot-round-cap:{ref}",)).fetchone()
        ):
            continue
        row = conn.execute("SELECT * FROM review_prs WHERE ref = ? AND closed_at IS NULL", (ref,)).fetchone()
        owner = None if row is None else find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        if row is None or owner is None:
            continue
        line = f"{row['url']} ({row['title']}): round {rounds}"
        due.setdefault((owner.handle, owner.conversation_id), (owner, []))[1].append((ref, line))
    sent: list[tuple[int, Recipient]] = []
    for owner, prs in due.values():
        listed = "\n".join(f"- {line}" for _, line in prs)
        text = (
            f"{config.review_bot_name} is at round 3 or later on:\n{listed}\nFrom now on, a finding that is not a "
            "defect the PR introduced gets an accepted-risk reply or a comment on an existing issue, not code; a new "
            f"issue only with {config.owner_name}'s OK."
        )
        message_id, recipient = tell_owner(conn, owner, text, now)
        sent.append((message_id, recipient))
        for ref, _ in prs:
            record_signal_post(conn, f"bot-round-cap:{ref}", message_id, now)
    return sent


def describe_bot_wait(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> str:
    waiting = [str(t["url"]) for t in map_row_to_bot_threads(row) if t["waiting_since"] is not None]
    parts = ["review requesting changes on the head"] if find_bot_blocking_review_at(conn, config, row) else []
    if waiting:
        threads = "thread" if len(waiting) == 1 else "threads"
        parts.append(f"{len(waiting)} must-fix {threads} ({', '.join(waiting[:BOT_WAIT_LINKS_MAX])})")
    return f"{config.review_bot_name}'s {' and '.join(parts)}"


def record_signal_post(conn: sqlite3.Connection, key: str, message_id: int, now: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO signal_posts (key, message_id, posted_at) VALUES (?, ?, ?)", (key, message_id, now)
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
