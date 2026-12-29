import itertools
import json
import re
import sqlite3
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bridge.backport import is_backport_base
from bridge.board import convert_item_id_to_question_ref
from bridge.config import Config, map_path_to_shown, slack_token_path
from bridge.domains import read_cached_projects
from bridge.guard import (
    BLOCKED_ON_GITHUB,
    CI_PENDING,
    CI_RED,
    COLLEAGUE_COMMENTS_OPEN,
    CONFLICTS,
    CONFLICTS_UNKNOWN,
    GITHUB_STALE_S,
    HELD,
    NOT_APPROVED,
    NOT_OWNER_REVIEWED,
    OWNER_COMMENTS_OPEN,
    READY,
    SLACK_QUESTION_OPEN,
    WAITS_ON_PR,
    find_dependency_wait,
    has_force_approval,
    list_merge_waits,
    load_open_siblings,
    map_row_to_colleague_block,
    map_row_to_merge_facts,
)
from bridge.refs import map_prefixes_to_key_re, map_ref_to_label
from bridge.restricted import map_row_to_files
from bridge.review_classify import (
    AGENT_PREFIX,
    HIS,
    WAKES_PER_HOUR_MAX,
)
from bridge.review_github import (
    is_loc_excluded,
    list_loc_excluded,
)
from bridge.review_marks import map_text_to_reviews
from bridge.review_merge import (
    can_ok_merge,
    is_approved,
    is_resolving_all_that_is_left,
    load_merge_ok,
    map_merge_block_to_label,
    map_row_to_answered_threads,
    map_row_to_approvers,
    map_row_to_merge_blocked_by_github,
    map_row_to_merge_ok_needs,
    map_row_to_threads_to_resolve,
)
from bridge.review_owner import _ISSUE_KEY_RE, Owner, find_owner  # pyright: ignore[reportPrivateUsage]
from bridge.review_stacks import (
    _map_ref_to_key,  # pyright: ignore[reportPrivateUsage]
    list_stacked_on,
)
from bridge.review_worktree import (
    DOC_SHA_CHARS,
    REVIEW_LARGE_LOC,
    map_row_to_doc_behind,
    map_row_to_doc_heads,
    map_worktree_to_workspace,
)
from bridge.transcript import map_iso_to_ms

GITHUB_EVERY_S = 90
COMMENT_MAX_CHARS = 300
WAITING_LONG_DAYS = 7
MS_PER_DAY = 86_400_000
VIDEO_GAP = "its doc has no video yet: the skill's section PR doc video"
USAGE_GAP = "description lacks How this will be used"
WAITING_FOR_OWNER = "waiting for you"
FIXED = "fixed"
COMMENTS_OPEN = "comments open"
_STATE_ORDER = {WAITING_FOR_OWNER: 0, FIXED: 1, COMMENTS_OPEN: 2, READY: 3, "published": 4}
WAITING_FOR_YOU = "waiting"
PUBLISHED = "published"
DRAFTS = "drafts"
BACKPORTS = "backports"
_GROUP_ORDER = (WAITING_FOR_YOU, READY, BACKPORTS, PUBLISHED, DRAFTS)
CI_RED_STATES = ("FAILURE", "ERROR")
# "(do not merge)" with no condition after it; "do not merge without OK" or "before staging" still wants a review.
DO_NOT_MERGE_RE = re.compile(r"\bdo[\s-]+not[\s-]+merge\b(?!\s+(?:without|before|until|till|after|unless)\b)", re.I)
_PERMALINK_TS_RE = re.compile(r"/archives/\w+/p(\d{10})(\d{6})(?:\D|$)")
_APPROVAL_LEFT = {
    NOT_OWNER_REVIEWED: "ready: publish or press Merge",
    HELD: "held for your review",
    OWNER_COMMENTS_OPEN: "your comments open",
    COLLEAGUE_COMMENTS_OPEN: "colleague's comments open",
    SLACK_QUESTION_OPEN: SLACK_QUESTION_OPEN,
    CI_RED: "CI red",
    CI_PENDING: "CI pending",
    CONFLICTS: "conflicts",
    CONFLICTS_UNKNOWN: "conflicts unknown",
    BLOCKED_ON_GITHUB: "blocked on GitHub",
    WAITS_ON_PR: "waits on another PR",
    NOT_APPROVED: "an approval",
}
BACKPORT_MERGE_PRESS_LEFT = "ready: press Merge"
"""A backport gets no Publish, so only the owner's Merge press is left for its lead's merge."""
PROJECT_SHORT_CHARS = 12
_BACKPORT_WAIT_WORDS = {
    NOT_APPROVED: "an approving review or a waiver",
    NOT_OWNER_REVIEWED: "the owner's word",
}


def map_events_to_rounds(comment_times: list[int], head_times: list[int]) -> tuple[int, bool]:
    """(finished rounds, comments still open). A head committed before the owner's comment is not a fix for it, whenever
    it was pushed."""
    events = sorted([(t, 0) for t in comment_times] + [(t, 1) for t in head_times])
    rounds = 0
    open_comments = False
    for _, is_head in events:
        if not is_head:
            open_comments = True
        elif open_comments:
            rounds += 1
            open_comments = False
    return rounds, open_comments


def map_row_to_backport_key(row: sqlite3.Row) -> str:
    """What a check's verdict holds for: its head and its base."""
    return f"{row['head_oid']} {row['base']}"


def map_row_to_approval_left(
    config: Config, row: sqlite3.Row, threads_to_resolve: int, waits_on: str | None = None
) -> str | None:
    """What an approved PR still waits for before its lead merges it. None when it is not approved, or is a draft,
    which waits on its owner first."""
    if not is_approved(row) or row["draft"]:
        return None
    if threads_to_resolve:
        return "resolve your threads"
    waits = list_merge_waits(map_row_to_merge_facts(config, row, row["merge_block"], waits_on))
    # The owner's word is the step left once the rest is done, so any other wait shows first.
    waits = tuple(sorted(waits, key=lambda wait: wait == NOT_OWNER_REVIEWED))
    if waits == (NOT_OWNER_REVIEWED,) and is_backport_base(config.backport_bases, str(row["base"])):
        return BACKPORT_MERGE_PRESS_LEFT
    # A wait this table lacks is shown by its own name: one unknown wait must not take the whole page down.
    return _APPROVAL_LEFT.get(waits[0], waits[0]) if waits else "ready to merge (lead)"


@dataclass(frozen=True)
class Overlap:
    paths: tuple[str, ...]
    waiting_ref: str | None
    """The newer PR, which needs a Related line naming the other; None when it is ready and the older a draft."""


def map_rows_to_overlaps(rows: Sequence[sqlite3.Row], config: Config) -> dict[tuple[str, str], Overlap]:
    """(ref, ref), in order, for two open PRs of one repo neither of which is stacked on the other. Files the line
    count leaves out (lock, generated, docs, images) do not count, nor does a backport: it changes its default-branch
    PR's files by design."""
    excluded = list_loc_excluded(config)
    children: dict[str, list[str]] = {}
    by_head = {(str(r["repo"]).casefold(), str(r["head"])): str(r["ref"]).casefold() for r in rows}
    by_oid = {str(r["head_oid"]): str(r["ref"]).casefold() for r in rows}
    for r in rows:
        ref = str(r["ref"]).casefold()
        # A PR retargeted past its parent still holds the parent's head among its commits, and stack_parent can come
        # back empty while the PR its base names is still open in this poll.
        parents = {by_oid.get(oid) for oid in json.loads(str(r["commit_oids"]))}
        parents |= {by_head.get((str(r["repo"]).casefold(), str(r["base"])))}
        if r["stack_parent"]:
            parents.add(str(r["stack_parent"]).casefold())
        for parent in parents - {None, ref}:
            children.setdefault(str(parent), []).append(ref)
    repos = {str(r["ref"]): str(r["repo"]).casefold() for r in rows}
    paths = {
        str(r["ref"]): {p for p in json.loads(str(r["files"])) if not is_loc_excluded(p, excluded)}
        for r in rows
        if r["files"] is not None and not is_backport_base(config.backport_bases, str(r["base"]))
    }
    by_ref = {str(r["ref"]): r for r in rows}
    found: dict[tuple[str, str], Overlap] = {}
    for a, b in itertools.combinations(sorted(paths), 2):
        shared = paths[a] & paths[b]
        if not shared or repos[a] != repos[b]:
            continue
        if _map_ref_to_key(b) in list_stacked_on(children, a.casefold()) or _map_ref_to_key(a) in list_stacked_on(
            children, b.casefold()
        ):
            continue
        older, newer = sorted((a, b), key=lambda ref: int(by_ref[ref]["number"]))
        # A draft never holds a ready PR.
        held_by_draft = by_ref[older]["draft"] and not by_ref[newer]["draft"]
        found[(a, b)] = Overlap(tuple(sorted(shared)), None if held_by_draft else newer)
    return found


def map_db_to_reviews(conn: sqlite3.Connection, config: Config, now: int) -> dict[str, object]:
    """The queue as the page shows it, read only from the database: a page poll makes no GitHub call."""
    poll = conn.execute("SELECT ok_at, error, error_at FROM review_poll WHERE id = 1").fetchone()
    rows = conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL ORDER BY updated_at DESC").fetchall()
    overlaps = map_rows_to_overlaps(rows, config)
    from bridge.asks import (
        map_asks_to_reworked_prs,
        map_asks_to_waited_prs,
    )  # asks loads pages, which the guard's modules must not

    waited = map_asks_to_waited_prs(conn, config)
    reworked = map_asks_to_reworked_prs(conn, config)
    return {
        "enabled": bool(config.review_org),
        "ok_at": poll["ok_at"] if poll else None,
        "github": {"ok_at": poll["ok_at"] if poll else None, "every_s": GITHUB_EVERY_S, "stale_s": GITHUB_STALE_S},
        "error": poll["error"] if poll else None,
        "large_loc": REVIEW_LARGE_LOC,
        "loc_excluded": list(list_loc_excluded(config)),
        "dry_run": config.review_post_dry_run,
        "mention_people": [name for name, _ in config.review_mention_people],
        "comment_max_chars": COMMENT_MAX_CHARS,
        "rules": [
            f"Lines are additions plus deletions of code, leaving out docs, images and "
            f"{', '.join(list_loc_excluded(config))}.",
            f"At {REVIEW_LARGE_LOC} lines or more a PR gets a document and a worktree: non-draft, not yet "
            "published, updated in the last 14 days.",
            f"Agents post under your account too, and start each comment with '{AGENT_PREFIX}' (never a PR "
            "description or a title); every other comment under it is yours.",
            "Your comments, the comments and change requests of colleagues and the review bot, and a PR a "
            f"colleague approved wake the PR's owner; at most {WAKES_PER_HOUR_MAX} wakes a PR an hour.",
            "Open: not a draft on GitHub, not published and not ready to merge, or held by its lead for your own "
            "review until you comment or review on GitHub or publish it after the hold (a held published PR stays "
            "under Published, marked held). Ready to merge "
            f"(lead): approved on GitHub (a colleague or {config.review_bot_name}), CI green or none, not a draft, no "
            "conflicts, no comment of yours open, and you published it or pressed Merge (not needed where its repo's "
            "merge setting is alone); its lead merges it and is told once. Published: "
            "you pressed Publish, or a post is on record. In progress: drafts on GitHub, whose owners are "
            "asked once to mark them ready there when they are, and PRs not yet past their gates (CI, review bot, "
            "missing reviews), and PRs an open ask of the owner's changes (its ref is a comment on the PR or "
            "its URL with #rework), until the ask waits on anyone or is done. "
            "A draft open for more than 14 days that names nothing it waits for is raised with its lead, "
            "again every 7 days.",
            *(
                [
                    f"Backports (lead merges): PRs onto {', '.join(config.backport_bases)}. They never enter your "
                    "queue: no number, no Slack post, no doc or worktree. Each is checked against the merged "
                    "default-branch PRs it names (per-hunk git patch-id); an identical one needs no colleague's "
                    "sign-off, and the rest of the merge rule still applies."
                ]
                if config.backport_bases
                else []
            ),
            f"GitHub is read every {GITHUB_EVERY_S} s: one GraphQL search per 25 PRs, about 160 of the account's "
            "5,000 points an hour, plus REST reads of comments and a 2-point read of review threads "
            "only for PRs whose time or open threads changed.",
            f"{convert_to_sentence_start(config.review_channel_name)} is read every minute with a Slack token in "
            f"{map_path_to_shown(slack_token_path())}, else every 5 minutes through "
            "the Slack connector. Any post there with a PR's link, by anyone, publishes the PR."
            " Nobody is told to request reviewers: the owner names who reviews.",
            "Numbers 1 to 3 run across questions and PRs: first PRs where only your own answered threads block the "
            "merge, so resolving them is all that is left; then urgent questions, other questions oldest first, PRs "
            "with fixes after your comments, then other PRs waiting for you by project priority, stacked parents "
            "first, smaller, older. PRs with your comments still open wait on their owner and get no number, and so "
            "do PRs ready to merge: their leads merge them.",
            f"A PR of {REVIEW_LARGE_LOC} lines or more is ready for you once its doc has a Checks list"
            f"{convert_reviews_to_naming(config.required_reviews)}; until then it gets no number. Under that, the PR "
            "body lists them.",
            *(
                [
                    "A PR whose doc has no video is in progress until the doc has one, or its lead registers it with "
                    "a reason for none, shown on its row. Docs first registered before the setting's time are exempt."
                ]
                if config.review_doc_video_since is not None
                else []
            ),
            "A PR whose title or description says it only enables something (off by default, an opt-in flag, behind a "
            "flag, step N of M, …) is ready for you once its description has a section headed How this will be used; "
            "its owner is told once. A line 'Not an enabling PR: <reason>' turns the check off; drafts are not "
            "checked.",
            "Two open PRs of one repo that change the same file (not lock, generated or docs files), neither stacked "
            "on the other: the newer one's (higher number) owner is told once, and only the newer one needs a line "
            "'Related: #N — stacked | independent because …' naming the other before it is ready for you. A draft "
            "never holds a ready PR, and drafts are not checked. A Related line saying independent does not make it "
            "wait for that PR's merge.",
            "A PR that an open task waits on (waiting on you or an approval, with the PR's link in its refs or wait "
            "reason) is marked 'task #N waits on this' and keeps its place in the list.",
        ],
        "prs": sorted(
            (
                {
                    **map_row_to_review(conn, config, row, now, overlaps, reworked),
                    "waiting_asks": waited.get(row["ref"].lower(), []),
                }
                for row in rows
            ),
            key=map_review_to_sort_key,
        ),
    }


def map_review_to_sort_key(pr: dict[str, object]) -> tuple[int, int]:
    """Group by group; within one, by state and then the newest first, as the sort is stable."""
    return _GROUP_ORDER.index(str(pr["group"])), _STATE_ORDER.get(str(pr["state"]), len(_STATE_ORDER))


def map_row_to_group(row: sqlite3.Row, config: Config) -> tuple[str, str]:
    """(group, why, in words). A draft waits for the owner only once GitHub says it is ready for review. A backport
    never enters their queue."""
    if is_backport_base(config.backport_bases, str(row["base"])):
        return BACKPORTS, f"a backport onto {row['base']}: its lead merges it once the merge rule holds"
    if row["merge_path"] == READY:
        return READY, "approved, CI green or none, nothing of yours open: its lead may merge it"
    if row["reviewed_at"]:
        return PUBLISHED, "you pressed Publish"
    if row["post_state"] == "external":
        return PUBLISHED, "a post is on record"
    if DO_NOT_MERGE_RE.search(str(row["title"])):
        return DRAFTS, "its title says do not merge; it joins Open once that is gone from the title"
    if row["held_at"] is not None and not row["draft"]:
        return WAITING_FOR_YOU, "its lead holds it for your own review"
    if row["draft"]:
        return DRAFTS, "a draft on GitHub; it joins Open once its owner marks it ready there"
    return WAITING_FOR_YOU, "open and not published"


def map_row_to_reviews_ran(row: sqlite3.Row) -> tuple[str, ...] | None:
    """The reviews its Checks list names: the doc's for a large PR, the body's under that. None: no section."""
    if int(row["loc"]) >= REVIEW_LARGE_LOC:
        return map_text_to_reviews(row["doc_reviews"]) if row["doc_file"] else None
    return map_text_to_reviews(row["body_reviews"])


def convert_to_sentence_start(text: str) -> str:
    return text[:1].upper() + text[1:]


def convert_reviews_to_naming(required: tuple[str, ...]) -> str:
    """' naming a Codex and a Claude review', or nothing when no review is required by name."""
    return f" naming {' and '.join(f'a {name}' for name in required)} review" if required else ""


def map_row_to_reviews_gap(row: sqlite3.Row, config: Config) -> str | None:
    """Why a large PR is not ready for the owner: its doc must have a Checks list naming each required review.
    None when it is ready, or small: a small PR's list goes in its body, unchecked."""
    if int(row["loc"]) < REVIEW_LARGE_LOC:
        return None
    if not row["doc_file"]:
        return "no doc yet"
    ran = map_row_to_reviews_ran(row)
    if ran is None:
        return "doc lists no reviews"
    missing = [name for name in config.required_reviews if name not in ran]
    return f"{' / '.join(missing)} review missing" if missing else None


def map_row_to_video_gap(row: sqlite3.Row, config: Config) -> str | None:
    """Why a PR whose doc has no video is not ready for the owner. A doc first registered before the config's time is
    exempt for good, also when registered again, so the setting takes nothing off their list; a draft hears it too."""
    since = config.review_doc_video_since
    if since is None or not row["doc_file"] or row["doc_first_at"] is None or int(row["doc_first_at"]) < since:
        return None
    if row["doc_has_video"] != 0 or row["doc_no_video_reason"]:
        return None
    return VIDEO_GAP if map_row_to_group(row, config)[0] in (WAITING_FOR_YOU, DRAFTS) else None


def map_row_to_usage_gap(row: sqlite3.Row) -> str | None:
    """Why a PR that says it only enables something is not ready for the owner; a draft is not checked yet."""
    return None if row["draft"] or not row["usage_missing"] else USAGE_GAP


def list_refs_lacking_related_line(row: sqlite3.Row, overlaps: Mapping[tuple[str, str], Overlap]) -> list[str]:
    """The PRs this one waits behind whose ref its body's Related lines do not name."""
    ref = str(row["ref"])
    related = {r.casefold() for r in json.loads(str(row["related_prs"]))}
    return [
        b if a == ref else a
        for (a, b), overlap in overlaps.items()
        if ref == overlap.waiting_ref and _map_ref_to_key(b if a == ref else a) not in related
    ]


def map_row_to_related_gap(row: sqlite3.Row, overlaps: Mapping[tuple[str, str], Overlap]) -> str | None:
    """Why a PR changing the same files as an older open PR is not ready for the owner: its body has no Related line
    naming that PR. A draft is not checked yet."""
    if row["draft"]:
        return None
    missing = list_refs_lacking_related_line(row, overlaps)
    return f"no Related line for {', '.join('#' + m.rpartition('#')[2] for m in missing)}" if missing else None


def map_since_to_waiting_days(since_ms: int, now: int) -> int | None:
    """Whole days since a start time in ms, from the 7th on; None before that."""
    days = (now - since_ms) // MS_PER_DAY
    return days if days >= WAITING_LONG_DAYS else None


def map_row_to_draft_days(row: sqlite3.Row, now: int) -> int | None:
    """Whole days a draft has been open, from its creation on GitHub, or from when the queue first saw it until a
    poll has read that; None for a PR that is no draft."""
    if not row["draft"]:
        return None
    return (now - (map_iso_to_ms(row["created_at"]) or int(row["first_seen_at"]))) // MS_PER_DAY


def map_gate_to_hold(config: Config, gate: str) -> str:
    """One gate reason in the words the In progress rows show."""
    bot = config.review_bot_name
    if gate.startswith("waits for CI ("):
        return "CI failing" if gate.removeprefix("waits for CI (").rstrip(")") in ("failure", "error") else "CI running"
    if gate.startswith(f"{bot} blocking"):
        return f"{bot} requested changes"
    if gate == f"{bot} has not reviewed the newest commit":
        return f"{bot} review pending"
    if gate == f"{bot} has must-fix threads open":
        return f"{bot} must-fix open"
    if gate in ("no doc yet", "doc lists no reviews"):
        return "review doc incomplete"
    if gate == VIDEO_GAP:
        return "doc has no video"
    if gate == USAGE_GAP:
        return "How-used section missing"
    if gate.startswith("no Related line"):
        return "Related line missing"
    return gate


def map_row_to_holds(config: Config, row: sqlite3.Row, gate: str | None) -> list[str]:
    """What keeps a PR in progress, one short phrase per gate; a GitHub draft is held by being a draft."""
    if row["draft"]:
        return ["draft"]
    return [map_gate_to_hold(config, part) for part in (gate or "").split("; ") if part]


@dataclass(frozen=True)
class ReviewWait:
    reason: str
    to_fix: str
    """The part its lead has to fix, or empty: CI still running or the bot not yet at a new head clears by itself."""


def find_review_wait(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> ReviewWait | None:
    """Why a PR waiting for the owner gets no place in their review order yet: CI is not green, or the review bot,
    in a repo it reviews, has not cleared its newest commit or has must-fix threads open."""
    if map_row_to_group(row, config)[0] != WAITING_FOR_YOU:
        return None
    waits: list[tuple[str, bool]] = []
    if row["checks"] not in (None, "SUCCESS"):
        waits.append((f"waits for CI ({str(row['checks']).lower()})", row["checks"] in CI_RED_STATES))
    if not row["bot_cleared"] and is_repo_reviewed_by_bot(conn, config, str(row["repo"])):
        if find_bot_blocking_review_at(conn, config, row) is not None:
            waits.append((f"{config.review_bot_name} blocking: changes requested", True))
        else:
            waits.append((f"{config.review_bot_name} has not reviewed the newest commit", False))
    if map_row_to_bot_threads(row):
        waits.append((f"{config.review_bot_name} has must-fix threads open", True))
    if not waits:
        return None
    return ReviewWait("; ".join(reason for reason, _ in waits), "; ".join(reason for reason, fix in waits if fix))


def is_repo_reviewed_by_bot(conn: sqlite3.Connection, config: Config, repo: str) -> bool:
    """The bot has left something on one of its PRs: a repo it never reviews keeps no PR out of the order."""
    bots = [login.casefold() for login in config.review_bot_logins]
    if not bots:
        return False
    found = conn.execute(
        f"""
        SELECT 1 FROM review_comments WHERE ref >= ? AND ref < ? AND lower(author) IN ({",".join("?" * len(bots))})
        LIMIT 1
        """,
        (f"pr:{repo}#", f"pr:{repo}$", *bots),
    ).fetchone()
    return found is not None


def find_bot_blocking_review_at(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> int | None:
    """When the review bot's latest review, of the head, requested changes; None when it did not. Its approvals are
    not kept, so the poll's clearance stands over a stale request."""
    bots = [login.casefold() for login in config.review_bot_logins]
    if not bots or row["bot_cleared"]:
        return None
    latest = conn.execute(
        f"""
        SELECT state, commit_id, created_at FROM review_comments
        WHERE ref = ? AND state IS NOT NULL AND lower(author) IN ({",".join("?" * len(bots))})
        ORDER BY created_at DESC LIMIT 1
        """,
        (row["ref"], *bots),
    ).fetchone()
    if latest is None or latest["commit_id"] != row["head_oid"] or latest["state"] != "CHANGES_REQUESTED":
        return None
    return int(latest["created_at"])


def find_bot_wait_since(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> int | None:
    """Since when the review bot's blocking review of the head, or one of its must-fix threads, has had no word from
    our account after it."""
    since = [int(t["waiting_since"]) for t in map_row_to_bot_threads(row) if t["waiting_since"] is not None]
    blocked_at = find_bot_blocking_review_at(conn, config, row)
    if (
        blocked_at is not None
        and not conn.execute(
            "SELECT 1 FROM review_comments WHERE ref = ? AND lower(author) = ? AND created_at > ? LIMIT 1",
            (row["ref"], config.review_author.casefold(), blocked_at),
        ).fetchone()
    ):
        since.append(blocked_at)
    return min(since, default=None)


def find_rereview_since(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> dict[str, int]:
    """Each colleague whose changes-requested review still stands though we answered it: their last word on the PR is
    older than a commit still on the PR or a reply of ours, and no thread or comment of theirs waits on us. Nobody
    until the PR's current threads and comments are read. By login, since our last such commit or reply: the time we
    spent answering is not theirs. GitHub keeps such a PR blocked until they re-review it, an approval from someone
    else or not."""
    ref = str(row["ref"])
    if (
        row["colleague_threads"] is None
        or row["colleague_comments"] is None
        or row["threads_read_for"] != row["threads_key"]
        or row["comments_read_for"] != row["updated_at"]
    ):
        return {}
    # The stored time of an inline comment is when it was drafted, so a review sent after our push can look older.
    owed = {login.casefold() for login in json.loads(str(row["colleague_threads"] or "[]"))}
    owed |= {login.casefold() for login in json.loads(str(row["colleague_comments"] or "[]"))}
    since: dict[str, int] = {}
    for login in json.loads(str(row["changes_requested_by"] or "[]")):
        if login.casefold() in owed:
            continue
        said_at = conn.execute(
            "SELECT max(created_at) FROM review_comments WHERE ref = ? AND lower(author) = ?", (ref, login.casefold())
        ).fetchone()[0]
        if said_at is None:
            continue
        answered_at = conn.execute(
            """
            SELECT max(at) FROM (
                SELECT committed_at AS at FROM review_heads
                WHERE ref = ? AND committed_at > ? AND oid IN (SELECT value FROM json_each(?))
                UNION ALL
                SELECT created_at FROM review_comments WHERE ref = ? AND lower(author) = ? AND created_at > ?
            )
            """,
            (ref, said_at, str(row["commit_oids"]), ref, config.review_author.casefold(), said_at),
        ).fetchone()[0]
        if answered_at is not None:
            since[login] = int(answered_at)
    return since


def map_logins_to_rereview_text(logins: Iterable[str]) -> str:
    return f"waiting on {', '.join(logins)} to re-review"


def map_row_to_bot_threads(row: sqlite3.Row) -> list[dict[str, Any]]:
    return json.loads(str(row["bot_threads"] or "[]"))


def map_row_to_review(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    now: int,
    overlaps: Mapping[tuple[str, str], Overlap] | None = None,
    reworked: Mapping[str, list[int]] | None = None,
) -> dict[str, object]:
    ref = str(row["ref"])
    his = [
        int(r[0])
        for r in conn.execute("SELECT created_at FROM review_comments WHERE ref = ? AND verdict = ?", (ref, HIS))
    ]
    heads = [int(r[0]) for r in conn.execute("SELECT committed_at FROM review_heads WHERE ref = ?", (ref,))]
    rounds, comments_open = map_events_to_rounds(his, heads)
    his_last_at = max(his, default=None)
    doc_at, doc_current = map_row_to_doc_heads(row)
    owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
    # Reviewers on a PR do not make it published: the owner decides, and only a known post counts.
    group, group_why = map_row_to_group(row, config)
    resolve_threads = map_row_to_threads_to_resolve(conn, config, row)
    siblings = load_open_siblings(conn, row)
    waits_on = find_dependency_wait(conn, config, row, siblings=siblings)
    wait = find_review_wait(conn, config, row)
    reviews_gap = (
        None
        if group == BACKPORTS
        else "; ".join(
            g
            for g in (
                map_row_to_reviews_gap(row, config),
                map_row_to_video_gap(row, config),
                map_row_to_usage_gap(row),
                map_row_to_related_gap(row, overlaps or {}),
            )
            if g
        )
        or None
    )
    can_publish = group in (WAITING_FOR_YOU, READY) and not row["reviewed_at"] and row["post_state"] != "external"
    published = group == PUBLISHED
    if published:
        state = "published"
    elif group == BACKPORTS:
        state = map_row_to_backport_state(config, row, waits_on)
    elif comments_open:
        state = COMMENTS_OPEN
    elif group == READY:
        state = READY
    else:
        state = FIXED if rounds else WAITING_FOR_OWNER
    # Ready on GitHub only because the review bot and the sandbox lane skip drafts: until it passes its gates it is
    # still in progress for the owner, unless it has their own answered threads left to resolve.
    gate = (wait.reason if wait else None) or reviews_gap
    if group == WAITING_FOR_YOU and gate and not (resolve_threads and is_resolving_all_that_is_left(row)):
        group, group_why = DRAFTS, f"in progress: {gate}"
    holds = map_row_to_holds(config, row, gate) if group == DRAFTS else []
    if group == WAITING_FOR_YOU and (asks := (reworked or {}).get(ref.lower())):
        named = ", ".join(f"ask #{ask_id}" for ask_id in asks)
        group, group_why, holds = DRAFTS, f"in progress: {named}", [named]
    issue_keys = _load_issue_keys_of_pr(conn, config, row, owner)
    project = find_project_of_issues(conn, issue_keys)
    rereview_since = find_rereview_since(conn, config, row)
    peer_review, peer_why = map_row_to_peer_review(row, rereview_since)
    return {
        "ref": ref,
        "label": map_ref_to_label(ref),
        "repo": row["repo"],
        "number": row["number"],
        "title": row["title"],
        "url": row["url"],
        "draft": bool(row["draft"]),
        "loc": row["loc"],
        "large": int(row["loc"]) >= REVIEW_LARGE_LOC,
        "checks": row["checks"],
        "state": state,
        "rounds": rounds,
        "fixed_at": max(heads) if state == FIXED else None,
        "first_seen_at": row["first_seen_at"],
        "waiting_days": map_since_to_waiting_days(int(row["first_seen_at"]), now),
        "draft_days": map_row_to_draft_days(row, now),
        "issue_keys": issue_keys,
        "project": project,
        "project_short": map_project_to_short(project, config.project_short_names),
        "peer_review": peer_review,
        "peer_review_why": peer_why,
        "issue_missing": bool(row["issue_missing"]),
        "restricted": map_row_to_restricted_marks(config, row),
        "open_threads": int(row["open_threads"] or 0),
        "his_open_threads": int(row["his_open_threads"] or 0),
        "his_last_at": his_last_at,
        "commits_after_his": sum(1 for t in heads if his_last_at is not None and t > his_last_at),
        "owner": owner.handle if owner else None,
        "owner_surface": owner.surface if owner else None,
        "lead": owner.lead if owner else None,
        "group": group,
        "group_why": group_why,
        "holds": holds,
        "held_since": max(heads, default=row["first_seen_at"]),
        "approved_by": json.loads(str(row["approved_by"])),
        "rereview_since": rereview_since,
        "approvers": map_row_to_approvers(row, config),
        "approval_left": map_row_to_approval_left(config, row, len(resolve_threads), waits_on),
        "waits_on": waits_on,
        "merge_state": "in queue" if row["in_merge_queue"] else row["merge_state"],
        "conflict_asked_at": row["conflict_asked_at"] if row["conflict_asked_oid"] == row["head_oid"] else None,
        "base": row["base"],
        "merge_block": row["merge_block"],
        "merge_block_label": map_merge_block_to_label(row["merge_block"]),
        "colleague_block": map_row_to_colleague_block(row),
        "slack_question": row["slack_question"],
        "resolve_threads": resolve_threads,
        "answered_threads": map_row_to_answered_threads(conn, row, now),
        "resolve_is_last": is_resolving_all_that_is_left(row),
        "can_publish": can_publish,
        "merge_path": row["merge_path"],
        "head_oid": row["head_oid"],
        "can_ok_merge": can_ok_merge(config, row, siblings),
        "persist_sandbox": bool(row["persist_sandbox"]),
        "sandbox_url": (
            f"/reviews/{row['repo']}/{row['number']}/sandbox"
            if config.has_sandbox(row["repo"]) and config.sandbox_app_url and row["sandbox_alive"]
            else None
        ),
        "merge_ok_needs": map_row_to_merge_ok_needs(row, siblings),
        "merge_blocked_by_github": map_row_to_merge_blocked_by_github(row),
        "merge_ok": load_merge_ok(conn, ref, str(row["head_oid"])),
        "merge_ok_to": owner.handle if owner else config.assistant_handle,
        "approval_waived": (
            f"waived by {config.owner_name} ({convert_item_id_to_question_ref(row['approval_waived_decision'])})"
            if row["approval_waived_at"] is not None
            else None
        ),
        "force_approved": map_row_to_force_approval_mark(config, row),
        "force_approved_why": (
            f"{config.review_bot_name}, head {str(row['force_approved_oid'])[:DOC_SHA_CHARS]}, no review: "
            f'"{row["force_approved_words"]}"'
            if has_force_approval(row)
            else None
        ),
        "held": f"held for {config.owner_name}" if row["held_at"] is not None else None,
        "held_why": row["held_why"],
        "held_by": row["held_by"],
        "held_at": row["held_at"],
        "backport_check": map_row_to_backport_check(row) if group == BACKPORTS else None,
        "bot_approved": bool(row["bot_approved"]),
        "reviews_ran": list(map_row_to_reviews_ran(row) or ()),
        "review_wait": wait.reason if wait else None,
        "reviews_gap": reviews_gap,
        "reviewed_at": row["reviewed_at"],
        "reviewed_by": row["reviewed_by"],
        "reviewed_oid": row["reviewed_oid"],
        "commits_since": count_commits_since(str(row["commit_oids"]), row["reviewed_oid"]),
        "has_sentence": bool(row["sentence"]),
        "description": row["sentence"],
        "stack_parent": row["stack_parent"],
        "depends_on": f"pr:{row['depends_on']}" if row["depends_on"] else None,
        "depends_on_label": map_ref_to_label(f"pr:{row['depends_on']}") if row["depends_on"] else None,
        "post_state": row["post_state"],
        "post_detail": row["post_detail"],
        "post_link": row["post_link"],
        "post_at": row["post_at"],
        "posted_at": map_row_to_posted_ms(row),
        "can_retry": row["post_state"] == "failed" and group != BACKPORTS,
        "can_repost": group != BACKPORTS
        and (row["post_state"] == "interrupted" or (row["post_state"] == "dry-run" and not config.review_post_dry_run)),
        "has_doc": bool(row["doc_file"]),
        "doc_url": f"/reviews/{row['repo']}/{row['number']}/doc" if row["doc_file"] and group != BACKPORTS else None,
        "doc_no_video": row["doc_no_video_reason"] if config.review_doc_video_since is not None else None,
        "doc_stale": bool(row["doc_file"]) and not doc_current,
        "doc_at": doc_at[:DOC_SHA_CHARS] if row["doc_file"] else None,
        "pr_at": str(row["head_oid"])[:DOC_SHA_CHARS],
        "doc_behind": map_row_to_doc_behind(row) if row["doc_file"] and not doc_current else None,
        "worktree_path": row["wt_path"],
        "worktree_url": map_worktree_to_url(Path(str(row["wt_path"]))) if row["wt_path"] else None,
        "worktree_state": row["wt_state"],
        "worktree_detail": row["wt_detail"],
        "worktree_stale": bool(row["wt_path"]) and row["wt_oid"] != row["head_oid"],
    }


def find_project_of_issues(conn: sqlite3.Connection, keys: Sequence[str]) -> str | None:
    """The Linear project of the first of its issues the cache knows one for; the poll already fetched them."""
    if not keys:
        return None
    cached = read_cached_projects(conn, list(keys))
    return next((cached[k] for k in keys if cached.get(k)), None)


def map_project_to_short(project: str | None, names: Mapping[str, str]) -> str | None:
    if project is None:
        return None
    if project in names:
        return names[project]
    if len(project) <= PROJECT_SHORT_CHARS:
        return project
    return project[: PROJECT_SHORT_CHARS - 1] + "…"


def map_row_to_peer_review(row: sqlite3.Row, rereview_since: Mapping[str, int]) -> tuple[str | None, str | None]:
    """What colleagues (not the owner, not the review bot) said on GitHub: the word for the cell, and all of it for the
    hover. Changes we still owe outrank a re-review we wait for, which outranks approvals, which outrank a bare
    request; request names are not stored, only their count."""
    changes = [c for c in json.loads(str(row["changes_requested_by"] or "[]")) if c not in rereview_since]
    rereviews = list(rereview_since)
    approved: list[str] = json.loads(str(row["approved_by"] or "[]"))
    requested = int(row["requested"] or 0)
    parts = [
        *([f"changes requested by {', '.join(changes)}"] if changes else []),
        *([map_logins_to_rereview_text(rereviews)] if rereviews else []),
        *([f"approved by {', '.join(approved)}"] if approved else []),
        *([f"{requested} review request{'s' if requested != 1 else ''} open"] if requested else []),
    ]
    if changes:
        word = f"changes by {changes[0]}" + (f" +{len(changes) - 1}" if len(changes) > 1 else "")
    elif rereviews:
        word = f"re-review by {rereviews[0]}" + (f" +{len(rereviews) - 1}" if len(rereviews) > 1 else "")
    elif approved:
        word = f"approved by {approved[0]}" + (f" +{len(approved) - 1}" if len(approved) > 1 else "")
    elif requested:
        word = f"requested: {requested}"
    else:
        return None, None
    return word, "; ".join(parts)


def map_row_to_restricted_marks(config: Config, row: sqlite3.Row) -> list[str]:
    """'<label>: needs <owner>'s team' for each restricted path the PR changes, so the owner sees it in the queue."""
    if not config.restricted_paths:
        return []
    files = map_row_to_files(row)
    return [f"{r.label}: needs {r.owner}'s team" for r in config.restricted_paths if any(r.covers(f) for f in files)]


def map_row_to_force_approval_mark(config: Config, row: sqlite3.Row) -> str | None:
    if not has_force_approval(row):
        return None
    if row["force_approved_url"] is None:
        return f"{config.owner_name}'s order to approve not confirmed"
    return f"approved on {config.owner_name}'s order"


def map_row_to_backport_check(row: sqlite3.Row) -> dict[str, object] | None:
    """The identical-diff check's last verdict, when one was made; `current` is false once the head moved past it."""
    if row["backport_reason"] is None:
        return None
    return {
        "waived": bool(row["backport_waived"]),
        "reason": row["backport_reason"],
        "current": row["backport_key"] == map_row_to_backport_key(row),
        "at": row["backport_at"],
    }


def map_worktree_to_url(path: Path) -> str:
    """Its workspace when it has one, which opens on the PR with the chat sidebar closed; the folder until then."""
    workspace = map_worktree_to_workspace(path)
    return f"vscode://file{urllib.parse.quote(str(workspace if workspace.exists() else path))}"


def _load_issue_keys_of_pr(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, owner: Owner | None
) -> list[str]:
    """What its title names, its branch's keys of a configured team, and the issues of the owning lead's chunks of
    work that name this PR. The body is not stored, so a key only there does not count."""
    ref = str(row["ref"])
    keys = set(_ISSUE_KEY_RE.findall(str(row["title"]).upper()))
    if config.issue_prefixes:
        branch_keys = map_prefixes_to_key_re(config.issue_prefixes, ignore_case=True).findall(str(row["head"]))
        keys.update(key.upper() for key in branch_keys)
    if owner is not None and owner.lead:
        for chunk in conn.execute(
            "SELECT refs FROM lead_work WHERE lead = ? AND done_at IS NULL", (owner.lead.lower(),)
        ):
            refs = [str(chunk_ref) for chunk_ref in json.loads(str(chunk["refs"]))]
            if ref in refs:
                keys.update(chunk_ref.removeprefix("issue:") for chunk_ref in refs if chunk_ref.startswith("issue:"))
    return sorted(keys)


def map_row_to_posted_ms(row: sqlite3.Row) -> int | None:
    """When the Slack message went out: its permalink's ts, else bridge's own send time; a dry run posted nothing."""
    match = _PERMALINK_TS_RE.search(str(row["post_link"] or ""))
    if match:
        return int(match.group(1)) * 1000 + int(match.group(2)) // 1000
    if row["post_state"] in ("posted", "posted-link-unknown"):
        return row["post_at"]
    return None


def count_commits_since(commit_oids: str, oid: str | None) -> int | None:
    """None when there is nothing to count from, or a force-push removed that commit from the history."""
    oids: list[str] = json.loads(commit_oids)
    if oid is None or oid not in oids:
        return None
    return len(oids) - 1 - oids.index(oid)


def map_row_to_backport_state(config: Config, row: sqlite3.Row, waits_on: str | None = None) -> str:
    """A backport is its lead's to merge, never the owner's to review: its state says what the lead waits on."""
    waits = list_merge_waits(map_row_to_merge_facts(config, row, row["merge_block"], waits_on))
    if not waits:
        return "lead merges: ready"
    words = {**_BACKPORT_WAIT_WORDS, WAITS_ON_PR: f"another PR ({waits_on})" if waits_on else "another PR"}
    return "lead merges: waiting on " + ", ".join(words.get(w, w) for w in waits)
