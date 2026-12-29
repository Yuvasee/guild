import json
import re
import sqlite3
from collections.abc import Sequence
from typing import Any, cast

from bridge.board import (
    SYSTEM_CONVERSATION,
    AddressError,
    Party,
    Recipient,
    convert_item_id_to_question_ref,
    resolve_handle,
    send_message,
)
from bridge.config import Config
from bridge.feed import REVIEW_QUEUE, resolve_tab
from bridge.guard import (
    READY,
    find_dependency_wait,
    has_force_approval,
    is_approved_row,
    list_merge_waits,
    load_open_siblings,
    map_row_to_colleague_block,
    map_row_to_dependency_blockers,
    map_row_to_merge_facts,
    map_siblings_to_wait,
    sync_claims_flag,
)
from bridge.review_classify import AGENT, AGENT_PREFIX, COLLEAGUE, HIS, HOUR_MS, REVIEWER, is_his_account
from bridge.review_owner import find_owner
from bridge.review_stacks import map_ref_to_stack_note
from bridge.review_worktree import DOC_SHA_CHARS

QUOTE_MAX_CHARS = 140
HIS_QUOTE_MAX_CHARS = 80
ANSWERED_SHOWN_MS = 24 * HOUR_MS
"""How long an agent's answer to one of the owner's threads stays on the page: the day the owner looks back on."""
THREADS_PAGE = 100
HELD_FOR_REVIEW = "held for your review"
OWNER_CARD_OPEN_SUFFIX = " for the owner is still open"
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def map_row_to_merge_block(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Why the owner's rule forbids merging, whatever the approvals: a thread they started is unresolved, or their last
    word has neither an answer nor a commit after it. None when nothing of theirs is open. Stored without a name: the
    page reads it to the owner, the merge guard to a lead."""
    reasons: list[str] = []
    if not _are_threads_current(row):
        reasons.append("review threads could not be read yet")
    threads = int(row["his_open_threads"] or 0)
    if threads:
        reasons.append(f"{threads} review thread{'s are' if threads > 1 else ' is'} unresolved")
    if _is_his_last_word_unanswered(conn, str(row["ref"])):
        reasons.append("the last comment has no answer and no commit after it")
    reasons.extend(map_url_to_open_owner_cards(conn, str(row["url"])))
    return "; ".join(reasons) or None


def map_url_to_open_owner_cards(conn: sqlite3.Connection, url: str) -> list[str]:
    """One reason per unanswered card for the owner that links exactly this PR's URL. Asks are left out: one usually
    names the PR that delivers it, so waiting on it would wait on the merge itself."""
    reasons: list[str] = []
    for item in conn.execute(
        "SELECT id, links FROM user_items WHERE kind IN ('decision', 'blocked') AND answered_at IS NULL "
        "AND resolved_at IS NULL AND links IS NOT NULL ORDER BY id"
    ):
        links: list[Any] = json.loads(item["links"])
        if any(isinstance(link, dict) and cast(dict[str, Any], link).get("url") == url for link in links):
            reasons.append(f"{convert_item_id_to_question_ref(item['id'])}{OWNER_CARD_OPEN_SUFFIX}")
    return reasons


def map_merge_block_to_label(merge_block: str | None) -> str | None:
    """The page's words for a stored merge block: open question cards wait on an answer, the rest are the owner's
    comments."""
    if not merge_block:
        return None
    reasons = merge_block.split("; ")
    cards = [r.removesuffix(OWNER_CARD_OPEN_SUFFIX) for r in reasons if r.endswith(OWNER_CARD_OPEN_SUFFIX)]
    comments = [r for r in reasons if not r.endswith(OWNER_CARD_OPEN_SUFFIX)]
    labels = ([f"Your comments: {'; '.join(comments)}"] if comments else []) + (
        [f"Waiting on your answer: {', '.join(cards)}"] if cards else []
    )
    return "; ".join(labels)


def _are_threads_current(row: sqlite3.Row) -> bool:
    return row["threads_key"] is None or row["threads_key"] == row["threads_read_for"]


def _is_his_last_word_unanswered(conn: sqlite3.Connection, ref: str) -> bool:
    his_last = conn.execute(
        "SELECT max(created_at) FROM review_comments WHERE ref = ? AND verdict = ?", (ref, HIS)
    ).fetchone()[0]
    if his_last is None:
        return False
    answered = conn.execute(
        """
        SELECT max(at) FROM (
            SELECT created_at AS at FROM review_comments WHERE ref = ?1 AND verdict IN (?2, ?3, ?4)
            UNION ALL SELECT committed_at FROM review_heads WHERE ref = ?1)
        """,
        (ref, AGENT, COLLEAGUE, REVIEWER),
    ).fetchone()[0]
    return answered is None or int(answered) < int(his_last)


def map_row_to_threads_to_resolve(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> list[dict[str, str]]:
    """The owner's open threads, each with its reply quoted, when they are all answered and nothing else of theirs
    blocks the merge: only resolving them is left, and that is their move. Empty while any of them still waits on its
    owner."""
    threads: list[dict[str, Any]] = json.loads(str(row["his_threads"] or "[]"))
    if not _are_threads_current(row) or not threads or len(threads) != int(row["his_open_threads"] or 0):
        return []
    if not all(_is_thread_answered(conn, config, str(row["ref"]), thread) for thread in threads):
        return []
    if _is_his_last_word_unanswered(conn, str(row["ref"])):
        return []
    return [{"url": str(t["url"]), "quote": map_reply_to_quote(str(t["last_body"]))} for t in threads]


def is_resolving_all_that_is_left(row: sqlite3.Row) -> bool:
    """Nothing but the owner's threads stands between the PR and a merge: ready, approved, green, the review bot clear
    at the head, no conflicts, and no thread of anyone else's open."""
    return (
        not row["draft"]
        and row["checks"] in (None, "SUCCESS")
        and bool(row["bot_cleared"])
        and bool(json.loads(str(row["approved_by"] or "[]")))
        and row["merge_state"] != "DIRTY"
        and int(row["open_threads"] or 0) == int(row["his_open_threads"] or 0)
    )


def _is_thread_answered(conn: sqlite3.Connection, config: Config, ref: str, thread: dict[str, Any]) -> bool:
    if not thread["replies"]:
        return False
    if not is_his_account(config, str(thread["last_author"])):
        return True
    if str(thread["last_body"]).lstrip().startswith(AGENT_PREFIX):
        return True
    verdict = conn.execute(
        "SELECT verdict FROM review_comments WHERE ref = ? AND comment_id = ?", (ref, thread["last_id"])
    ).fetchone()
    return verdict is not None and verdict[0] == AGENT


def map_reply_to_quote(body: str, limit: int = QUOTE_MAX_CHARS) -> str:
    text = " ".join(body.strip().removeprefix(AGENT_PREFIX).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def map_row_to_answered_threads(conn: sqlite3.Connection, row: sqlite3.Row, now: int) -> list[dict[str, object]]:
    """The owner's threads an agent answered in the last day, with the commits the answer names. An agent resolves a
    thread under the owner's login too, so the answer, not the resolver, tells that the owner's point was handled."""
    ref = str(row["ref"])
    replies = conn.execute(
        """
        SELECT h.url, h.body AS his_body, r.body, r.created_at FROM review_comments h
        JOIN review_comments r ON r.ref = h.ref AND r.parent_id = h.comment_id AND r.verdict = ?
        WHERE h.ref = ? AND h.verdict = ? AND h.parent_id IS NULL
        ORDER BY r.created_at
        """,
        (AGENT, ref, HIS),
    ).fetchall()
    latest = {str(r["url"]): r for r in replies if int(r["created_at"]) >= now - ANSWERED_SHOWN_MS}
    if not latest:
        return []
    open_urls = {str(t["url"]) for t in json.loads(str(row["his_threads"] or "[]"))}
    # GitHub lists 100 threads at most: past that, a thread missing from the open ones may still be open.
    key = row["threads_key"]
    known = key is not None and _are_threads_current(row) and len(str(key).rpartition("|")[2]) < THREADS_PAGE
    oids = [str(r[0]) for r in conn.execute("SELECT oid FROM review_heads WHERE ref = ?", (ref,))]
    answered: list[dict[str, object]] = []
    for url, reply in latest.items():
        commits = [
            {"sha": sha, "url": f"{row['url']}/commits/{found[0]}"}
            for sha in dict.fromkeys(_SHA_RE.findall(str(reply["body"])))
            if len(found := [o for o in oids if o.startswith(sha)]) == 1
        ]
        answered.append(
            {
                "url": url,
                "his": map_reply_to_quote(str(reply["his_body"]), HIS_QUOTE_MAX_CHARS),
                "quote": map_reply_to_quote(str(reply["body"])),
                "commits": commits,
                "resolved": url not in open_urls if known else None,
            }
        )
    return answered


def store_merge_blocks(conn: sqlite3.Connection, config: Config) -> None:
    end_reviewed_holds(conn)
    slack_questions = map_slack_posts_to_question_waits(conn, config)
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall():
        # The owner's comments reopen the telling, so once they are settled the lead hears it is ready again.
        conn.execute(
            """
            UPDATE review_prs SET merge_block = ?1, slack_question = ?4,
                                  merge_told_at = CASE WHEN ?1 IS NULL AND ?2 IS NULL AND ?4 IS NULL
                                                       THEN merge_told_at END
            WHERE ref = ?3
            """,
            (
                map_row_to_merge_block(conn, row),
                map_row_to_colleague_block(row),
                row["ref"],
                slack_questions.get(str(row["ref"])),
            ),
        )
    # Every block is current before any is read: a PR waits on its siblings' blocks.
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall():
        waits_on = find_dependency_wait(conn, config, row)
        conn.execute(
            "UPDATE review_prs SET merge_path = ? WHERE ref = ?",
            (map_row_to_merge_path(config, row, row["merge_block"], waits_on), row["ref"]),
        )
    # The shell hook reaches the guard only while its flag is up.
    sync_claims_flag(conn)


def map_slack_posts_to_question_waits(conn: sqlite3.Connection, config: Config) -> dict[str, str]:
    """By PR ref, the wait for each colleague the owner's review post asked, until one of them replies in its thread."""
    names = {slack_id: name for name, slack_id in config.review_mention_people}
    waits: dict[str, str] = {}
    for row in conn.execute(
        """
        SELECT p.ref, s.asked_ids FROM review_prs p
        JOIN review_slack_posts s ON s.repo = lower(p.repo) AND s.number = p.number
        WHERE p.closed_at IS NULL AND s.asked_ids IS NOT NULL AND s.answered_at IS NULL
        """
    ):
        asked_ids: list[str] = json.loads(str(row["asked_ids"]))
        asked = [names.get(slack_id, slack_id) for slack_id in asked_ids]
        waits[str(row["ref"])] = f"waiting for {' or '.join(asked)}'s reply to the question in Slack"
    return waits


def end_reviewed_holds(conn: sqlite3.Connection) -> None:
    """A hold waits for the owner's word given after it: their comment or review on GitHub, or their Publish. A post
    in the channel is no one's word in particular, and its time is when it was found, so it ends no hold."""
    conn.execute(
        """
        UPDATE review_prs SET held_at = NULL, held_by = NULL, held_why = NULL
        WHERE held_at IS NOT NULL AND (
            reviewed_at >= held_at
            OR EXISTS (SELECT 1 FROM review_comments c
                       WHERE c.ref = review_prs.ref AND c.verdict = ? AND c.created_at >= review_prs.held_at)
        )
        """,
        (HIS,),
    )


def map_row_to_merge_path(
    config: Config, row: sqlite3.Row, merge_block: str | None, waits_on: str | None = None
) -> str | None:
    """READY when the owner's rule lets the PR's lead merge it: reviewed by the owner, approved, CI green, not a draft,
    no conflicts, nothing of the owner's open and no PR it merges after in the way. A Slack post alone is no review."""
    return None if list_merge_waits(map_row_to_merge_facts(config, row, merge_block, waits_on)) else READY


def is_approved(row: sqlite3.Row) -> bool:
    """GitHub-approved, by a colleague or by the review bot alone, or the owner's answered decision stands in."""
    return (
        bool(row["bot_approved"])
        or bool(json.loads(str(row["approved_by"] or "[]")))
        or row["approval_waived_at"] is not None
    )


def map_row_to_approvers(row: sqlite3.Row, config: Config) -> list[str]:
    """Whose standing verdict on GitHub is APPROVED: colleagues by login, the review bot by its name."""
    people: list[str] = json.loads(str(row["approved_by"] or "[]"))
    return [*people, config.review_bot_name] if row["bot_approved"] else people


def map_row_to_approval_words(row: sqlite3.Row, config: Config) -> str:
    """Who approved, for a notice: an owner's waiver is no GitHub approval, so a branch rule may still refuse it."""
    if approvers := map_row_to_approvers(row, config):
        forced = f" ({config.review_bot_name} on {config.owner_name}'s order, not a review)"
        return f"approved on GitHub by {', '.join(approvers)}{forced if has_force_approval(row) else ''}"
    decision = row["approval_waived_decision"]
    ref = f" ({convert_item_id_to_question_ref(int(decision))})" if decision is not None else ""
    return (
        f"no approval on GitHub; {config.owner_name}'s decision{ref} stands in for one, so GitHub may still refuse "
        "the merge until someone approves it"
    )


class MergeOkRefused(Exception):
    pass


def can_ok_merge(config: Config, row: sqlite3.Row, siblings: Sequence[sqlite3.Row] = ()) -> bool:
    """The owner may OK its merge from the page: see map_row_to_merge_ok_needs."""
    return map_row_to_merge_ok_needs(row, siblings) is None


def map_row_to_merge_ok_needs(row: sqlite3.Row, siblings: Sequence[sqlite3.Row] = ()) -> str | None:
    """What keeps the Merge button off, or None: open, not a draft, not stacked (a stacked PR merges after the one
    under it), approved by the review bot at its head or by a colleague, no PR it merges after still open (for a
    backport, its default-branch PRs merged), CI green or none, GitHub would not refuse it, and each open sibling
    ready on the same terms."""
    return map_row_to_own_merge_ok_needs(row) or map_siblings_to_wait(
        row, siblings, lambda sibling: map_row_to_own_merge_ok_needs(sibling, with_siblings=False)
    )


def map_row_to_own_merge_ok_needs(row: sqlite3.Row, with_siblings: bool = True) -> str | None:
    if not is_mergeable_but_for_ci(row):
        return map_row_to_unmergeable_why(row)
    if blockers := map_row_to_dependency_blockers(row, with_siblings):
        return blockers[0]
    if row["checks"] not in (None, "SUCCESS"):
        return "CI is not green"
    if row["merge_state"] == "BLOCKED":
        return "GitHub would refuse it: branch protection wants an approval it does not have yet"
    if block := map_row_to_colleague_block(row):
        return f"a colleague's comments are not processed: {block}"
    if row["slack_question"]:
        return str(row["slack_question"])
    if row["held_at"] is not None:
        return (
            f"{HELD_FOR_REVIEW} ({row['held_why']}): no merge until you comment or review on GitHub, publish it after "
            "the hold, or it is unheld"
        )
    return None


def is_mergeable_but_for_ci(row: sqlite3.Row) -> bool:
    return row["closed_at"] is None and not row["draft"] and row["stack_parent"] is None and is_approved_row(row)


def map_row_to_unmergeable_why(row: sqlite3.Row) -> str:
    if row["closed_at"] is not None:
        return "closed"
    if row["draft"]:
        return "a draft"
    if row["stack_parent"] is not None:
        return "stacked: it merges after the PR under it"
    return "needs a colleague's approval or the review bot's approval of its newest commit"


def map_row_to_merge_blocked_by_github(row: sqlite3.Row) -> str | None:
    """Why the Merge button shows disabled: CI is red only because GitHub refused to run it at this head."""
    if row["checks"] != "FAILURE" or row["ci_blocked_for"] != row["head_oid"] or not is_mergeable_but_for_ci(row):
        return None
    return row["ci_blocked_by"]


def load_merge_ok(conn: sqlite3.Connection, ref: str, head_oid: str) -> dict[str, object] | None:
    """The owner's OK for the PR's head, else their latest; `current` is false when it was given for another head.
    A head force-pushed back to one already OKed has its OK again."""
    row = conn.execute(
        "SELECT * FROM review_merge_oks WHERE ref = ? ORDER BY head_oid = ? DESC, given_at DESC LIMIT 1",
        (ref, head_oid),
    ).fetchone()
    if row is None:
        return None
    return {
        "by": row["given_by"],
        "at": row["given_at"],
        "sent_to": row["sent_to"],
        "no_owner": bool(row["no_owner"]),
        "head": str(row["head_oid"])[:DOC_SHA_CHARS],
        "current": row["head_oid"] == head_oid,
    }


def record_merge_ok(
    conn: sqlite3.Connection, config: Config, ref: str, head_oid: str, by: str, now: int
) -> tuple[int, Recipient]:
    """The owner OKs merging the PR at this head: its owning session is told to merge it, or, with none, the assistant
    is asked to find one. Bridge itself never merges."""
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    if row is None or row["closed_at"] is not None:
        raise MergeOkRefused(f"{ref} is not an open PR in the queue")
    siblings = load_open_siblings(conn, row)
    if not can_ok_merge(config, row, siblings):
        raise MergeOkRefused(f"{ref} cannot get a merge OK: {map_row_to_merge_ok_needs(row, siblings)}")
    if head_oid != row["head_oid"]:
        raise MergeOkRefused(f"{ref} has new commits since the page showed it; look at them first")
    if conn.execute("SELECT 1 FROM review_merge_oks WHERE ref = ? AND head_oid = ?", (ref, head_oid)).fetchone():
        raise MergeOkRefused(f"the merge OK for {ref} at this commit was already sent")
    owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
    try:
        recipient = (
            resolve_tab(conn, owner.conversation_id, owner.handle)
            if owner is not None
            else resolve_handle(conn, config.assistant_handle)
        )
    except AddressError as exc:
        raise MergeOkRefused(f"no session owns {ref}, and {config.assistant_handle} cannot be reached: {exc}") from exc
    text = map_merge_ok_to_text(config, row, owner is None) + map_ref_to_stack_note(conn, ref)
    result = send_message(conn, Party(SYSTEM_CONVERSATION, "bridge"), [recipient], "info", text, now)
    conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (REVIEW_QUEUE, result.message_id))
    conn.execute(
        "INSERT INTO review_merge_oks (ref, head_oid, given_by, given_at, sent_to, no_owner, message_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ref, head_oid, by, now, recipient.handle, int(owner is None), result.message_id),
    )
    # The press is the owner's word for this head only, so the guard lets the merge through until a new commit.
    conn.execute("UPDATE review_prs SET merge_ok_oid = ? WHERE ref = ?", (head_oid, ref))
    return result.message_id, recipient


def map_merge_ok_to_text(config: Config, row: sqlite3.Row, no_owner: bool) -> str:
    url, oid = row["url"], row["head_oid"]
    command = f"gh pr merge {url} --match-head-commit {oid}"
    given = (
        f"{config.owner_name_at_start} OKs merging {url} ({row['title']}) at {oid}: they pressed Merge on the Guild "
        f"page, as it is approved and CI is green. A new commit voids this OK."
    )
    if no_owner:
        return (
            f"{given} No session owns it, so it came to you: find its lead and pass this on, to merge it now through "
            f"the guard as usual ({command})."
        )
    return f"{given} Merge it now, through the guard as usual: {command}. Deploys still need {config.owner_name}."


def record_approval_waiver(conn: sqlite3.Connection, ref: str, decision: int, by: str, now: int) -> str:
    """The owner's answered decision stands in for an approving GitHub review; returns their answer, quoted back."""
    item = conn.execute("SELECT kind, answer FROM user_items WHERE id = ?", (decision,)).fetchone()
    if item is None or item["kind"] not in ("decision", "blocked"):
        raise ValueError(f"#{decision} is not a decision or blocked post on the page")
    if not str(item["answer"] or "").strip():
        raise ValueError(f"#{decision} has no answer from the owner yet")
    row = conn.execute("SELECT closed_at FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    if row is None or row["closed_at"] is not None:
        raise ValueError(f"{ref} is not an open PR in the queue")
    conn.execute(
        "UPDATE review_prs SET approval_waived_at = ?, approval_waived_by = ?, approval_waived_decision = ? "
        "WHERE ref = ?",
        (now, by, decision, ref),
    )
    return str(item["answer"])


def clear_approval_waiver(conn: sqlite3.Connection, ref: str) -> None:
    conn.execute(
        "UPDATE review_prs SET approval_waived_at = NULL, approval_waived_by = NULL, approval_waived_decision = NULL "
        "WHERE ref = ?",
        (ref,),
    )
