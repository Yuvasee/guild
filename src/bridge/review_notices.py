import json
import re
import sqlite3
import time
from dataclasses import dataclass

from bridge.asks import list_stale_ask_lines
from bridge.backport import is_backport_base
from bridge.board import (
    BODY_MAX_CHARS,
    SYSTEM_CONVERSATION,
    AddressError,
    MessageStateError,
    Party,
    Recipient,
    resolve_handle,
    send_message,
)
from bridge.cli_asks import convert_ms_to_age
from bridge.config import Config, read_overlay
from bridge.feed import REVIEW_QUEUE, resolve_tab
from bridge.guard import READY, map_row_to_dependency_blockers
from bridge.issue_sync import list_stale_issue_lines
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
    is_his_account,
)
from bridge.review_merge import is_resolving_all_that_is_left, map_row_to_approval_words, map_row_to_threads_to_resolve
from bridge.review_owner import Owner, find_lead_above, find_owner
from bridge.review_queue import (
    WAITING_FOR_YOU,
    Overlap,
    find_bot_blocking_review_at,
    find_bot_wait_since,
    find_rereview_since,
    find_review_wait,
    list_refs_lacking_related_line,
    map_logins_to_rereview_text,
    map_row_to_bot_threads,
    map_row_to_draft_days,
    map_row_to_group,
    map_row_to_related_gap,
    map_row_to_reviews_gap,
    map_row_to_usage_gap,
    map_row_to_video_gap,
    map_rows_to_overlaps,
)
from bridge.review_stacks import map_ref_to_stack_note
from bridge.transcript import map_iso_to_ms

BOT_WAIT_OWNER_MS = 60 * 60 * 1000
BOT_WAIT_ASSISTANT_MS = 2 * 60 * 60 * 1000
BOT_WAIT_OWNER_GRACE_MS = 60 * 60 * 1000
"""The owner's time to answer before the assistant hears of it, so a long wait found at once is not both at once."""
BOT_WAIT_LINKS_MAX = 5
BOT_ROUND_CAP = 3
OVERLAP_KEY = "overlap:"
OVERLAP_SEEN_KEY = "overlap-seen:"
OVERLAP_PATHS_SHOWN = 3
OVERLAP_NAME_MAX_CHARS = 120
"""A path or title in the overlap notice is cut to this, so the notice stays under the board's message limit."""
GATE_SEEN_KEY = "gate-seen:"
GATE_TOLD_KEY = "gate-told:"
GATE_FORMAL_KEY = "gate-formal:"
GATE_LEAD_KEY = "gate-lead:"
FORMAL_REMIND_EVERY_MS = 2 * HOUR_MS
FORMAL_LEAD_AFTER_MS = 4 * HOUR_MS
GATE_REMIND_AFTER_MS = 4 * HOUR_MS
GATE_REMIND_EVERY_MS = 24 * HOUR_MS
GATE_LISTED_AFTER_MS = 24 * HOUR_MS
STALE_LIST_KEY = "stale-list"
STALE_LIST_EVERY_MS = 24 * HOUR_MS
GATE_WORDS_MAX_CHARS = 150
"""A gate's words in a notice are cut to this, so a PR's line with all its gates stays under NOTICE_LINE_MAX_CHARS and
is never cut: a reminder records every gate on a line it sends as told."""
NOTICE_LINE_MAX_CHARS = 1500
"""A line of a listing notice is cut to this, so one line always fits the board's message limit with its head."""
STALE_DRAFT_KEY = "stale-draft:"
STALE_DRAFT_AFTER_MS = 7 * 24 * HOUR_MS
STALE_DRAFT_READ_WITHIN_MS = HOUR_MS
"""A draft is judged only on a read of GitHub this recent: while reads fail, its stored last change is old news."""
DRAFT_AGE_KEY = "draft-age:"
DRAFT_AGE_TOLD_AFTER_DAYS = 14
DRAFT_AGE_TOLD_EVERY_MS = 7 * 24 * HOUR_MS


@dataclass(frozen=True)
class WakeItem:
    verdict: str
    author: str
    state: str | None
    url: str
    body: str
    version: str | None = None


_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_SUMMARY_MARKER = re.compile(r"<!--\s*\w+:pr-summary")
_FINDING = re.compile(r"(?:💡|⚠\ufe0f?|🚫)\s*\*\*")
_MARKER_SHA = re.compile(r"\bsha=([0-9a-f]{7,40})")
VERSION_CHARS = 7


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
            SELECT comment_id, verdict, author, state, body, url, commit_id FROM review_comments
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
        items = [i for r in rows if (i := map_row_to_item(r)) is not None]
        if not items:
            conn.executemany(
                "UPDATE review_comments SET told_at = ? WHERE ref = ? AND comment_id = ?",
                [(now, ref, r["comment_id"]) for r in rows],
            )
            continue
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


def map_row_to_item(row: sqlite3.Row) -> WakeItem | None:
    """A review bot's comment keeps its finding lines (priority and title), or else its first line that is not a
    heading, with the version it reviewed; its PR recap and markers are cut. A comment left with nothing gives None,
    except changes requested, which still wakes the owner. Others' words stay whole."""
    body, verdict, state = str(row["body"]), str(row["verdict"]), row["state"]
    item = WakeItem(verdict, str(row["author"] or ""), state, str(row["url"]), body)
    if verdict != REVIEWER:
        return item
    markers = " ".join(_HTML_COMMENT.findall(body))
    sha = row["commit_id"] or (m.group(1) if (m := _MARKER_SHA.search(markers)) else None)
    lines = [line.strip() for line in _HTML_COMMENT.sub("", body).splitlines() if line.strip()]
    shown: list[str] = []
    if not _SUMMARY_MARKER.search(body):
        shown = [x for x in lines if _FINDING.match(x)] or [x for x in lines if not x.startswith("#")][:1]
    if not shown and state != CHANGES_REQUESTED:
        return None
    return WakeItem(verdict, item.author, state, item.url, "\n".join(shown), sha[:VERSION_CHARS] if sha else None)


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
    lines.append(f"Start each GitHub comment with '{AGENT_PREFIX}' and post it with plain gh in Bash (bridge skill).")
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
        if item.version:
            label += f" (version {item.version})"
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


KEPT_SANDBOX_HOLD = "keeps its sandbox: remove the keep-sandbox flag from the body, or merge by hand"
"""A merge's clean-up deletes the PR's sandbox and its seeded data."""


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
        if row["persist_sandbox"]:
            text += f" Bridge does not merge it by itself: it {KEPT_SANDBOX_HOLD}."
        text += map_ref_to_stack_note(conn, str(row["ref"]))
        sent.append(tell_owner(conn, owner, text, now))
        conn.execute("UPDATE review_prs SET merge_told_at = ? WHERE ref = ?", (now, row["ref"]))
    return sent


STACK_MERGED_KEY = "stack-merged:"
"""signal_posts rows, one per merged parent and stacked PR; message_id 0 until its owner is told."""


def record_stack_parent_merges(
    conn: sqlite3.Connection, merged: list[str], stacked_before: dict[str, str | None], now: int
) -> None:
    """stacked_before is each open PR's stack parent before this poll: GitHub retargets the stacked ones on merge.
    A poll that saw the retarget before the merge lost it, so the parent's head among a PR's commits counts too."""
    for parent in merged:
        row = conn.execute("SELECT repo, head_oid FROM review_prs WHERE ref = ?", (parent,)).fetchone()
        conn.execute(
            """
            INSERT OR IGNORE INTO signal_posts (key, message_id, posted_at)
            SELECT ? || ref, 0, ? FROM review_prs
            WHERE closed_at IS NULL AND repo = ? AND (ref IN (SELECT value FROM json_each(?))
                OR (stack_parent IS NULL AND ? IN (SELECT value FROM json_each(commit_oids))))
            """,
            (
                f"{STACK_MERGED_KEY}{parent}|",
                now,
                row["repo"],
                json.dumps([ref for ref, before in stacked_before.items() if before == parent]),
                row["head_oid"],
            ),
        )


def tell_stack_parent_merged(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """One message per merged parent and owner. With no owner it waits for one."""
    if not config.stack_parent_merged_notice:
        return []
    due: dict[tuple[str, str, str], tuple[Owner, list[sqlite3.Row], list[str]]] = {}
    for (key,) in conn.execute(
        "SELECT key FROM signal_posts WHERE substr(key, 1, ?) = ? AND message_id = 0 ORDER BY key",
        (len(STACK_MERGED_KEY), STACK_MERGED_KEY),
    ).fetchall():
        parent, ref = str(key).removeprefix(STACK_MERGED_KEY).split("|")
        row = conn.execute("SELECT * FROM review_prs WHERE ref = ? AND closed_at IS NULL", (ref,)).fetchone()
        if row is None:
            conn.execute("DELETE FROM signal_posts WHERE key = ?", (key,))
            continue
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        _, rows, keys = due.setdefault((parent, owner.handle, owner.conversation_id), (owner, [], []))
        rows.append(row)
        keys.append(key)
    sent: list[tuple[int, Recipient]] = []
    for (parent, _, _), (owner, rows, keys) in due.items():
        merged = conn.execute("SELECT url, base FROM review_prs WHERE ref = ?", (parent,)).fetchone()
        chain = [link for r in rows for link in _list_stack_links(conn, str(r["ref"]), str(r["url"]))]
        then = f" Then merge each into the PR stacked on it, in this order: {', '.join(chain)}." if chain else ""
        text = (
            f"{merged['url']} merged; merge {merged['base']} into {', '.join(str(r['url']) for r in rows)} "
            f"(a plain merge, no rebase), so each keeps its own diff.{then}"
        )
        message_id, recipient = tell_owner(conn, owner, text, now)
        sent.append((message_id, recipient))
        for key in keys:
            record_signal_post(conn, key, message_id, now)
    return sent


def _list_stack_links(conn: sqlite3.Connection, ref: str, url: str) -> list[str]:
    """'<parent> into <child>' for every open PR stacked on ref, however deep, parents first."""
    links: list[str] = []
    for child_ref, child_url in conn.execute(
        "SELECT ref, url FROM review_prs WHERE stack_parent = ? AND closed_at IS NULL ORDER BY number", (ref,)
    ).fetchall():
        links.append(f"{url} into {child_url}")
        links += _list_stack_links(conn, str(child_ref), str(child_url))
    return links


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
    """An open PR whose branch, title and body (with pr_issue_in_title_or_branch: branch and title) name no issue: its
    owner is told once per head. With no owner it waits for one; once the PR names an issue the marks are forgotten."""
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
        put = f"add 'Fixes {example}' to the body"
        if config.pr_issue_in_title_or_branch:
            put = (
                f"put '{example}: ' at the start of the title "
                f"(and 'Fixes {example}' in the body when it finishes the issue)"
            )
        text = (
            f"{row['url']} ({row['title']}) names no Linear issue; its CI needs one: `guild linear search|create`, "
            f"then {put}."
        )
        message_id, recipient = tell_owner(conn, owner, text, now)
        sent.append((message_id, recipient))
        record_signal_post(conn, key, message_id, now)
    return sent


def tell_overlaps(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Two open PRs changing the same files: the newer one's owner is told once per pair, and only while it is the PR
    that waits. A PR with no owner yet waits for one; a pair that no longer overlaps is forgotten. A pair is told only
    when the poll before also found it: a PR opened on the default branch and retargeted seconds later shows its
    parent's files until the next poll."""
    rows = conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall()
    by_ref = {str(r["ref"]): r for r in rows}
    overlaps = map_rows_to_overlaps(rows, config)
    seen_before = {
        str(r[0]).removeprefix(OVERLAP_SEEN_KEY)
        for r in conn.execute(
            "SELECT key FROM signal_posts WHERE substr(key, 1, ?) = ?", (len(OVERLAP_SEEN_KEY), OVERLAP_SEEN_KEY)
        )
    }
    pairs_now = {f"{a}|{b}" for a, b in overlaps}
    conn.executemany(
        "DELETE FROM signal_posts WHERE key = ?", [(f"{OVERLAP_SEEN_KEY}{p}",) for p in seen_before - pairs_now]
    )
    conn.executemany(
        "INSERT INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)",
        [(f"{OVERLAP_SEEN_KEY}{p}", now) for p in pairs_now - seen_before],
    )
    newer = {(a, b): max(a, b, key=lambda ref: int(by_ref[ref]["number"])) for a, b in overlaps}
    all_keys = {f"{OVERLAP_KEY}{a}|{b}|{ref}" for (a, b), ref in newer.items()}
    keys = {f"{OVERLAP_KEY}{a}|{b}|{ref}": ((a, b), ref) for (a, b), ref in newer.items() if f"{a}|{b}" in seen_before}
    # Not told while nobody waits: an older draft marked ready makes the newer PR wait, and it must hear then.
    keys = {key: value for key, value in keys.items() if overlaps[value[0]].waiting_ref}
    told = {
        str(r[0])
        for r in conn.execute(
            "SELECT key FROM signal_posts WHERE substr(key, 1, ?) = ?", (len(OVERLAP_KEY), OVERLAP_KEY)
        )
    }
    conn.executemany("DELETE FROM signal_posts WHERE key = ?", [(key,) for key in told - all_keys])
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
        only_this = {pair: overlaps[pair]}
        asked = [str(by_ref[ref]["url"]) for ref in pair if list_refs_lacking_related_line(by_ref[ref], only_this)]
        message_id, recipient = tell_owner(
            conn, owner, map_overlap_to_text(by_ref[pair[0]], by_ref[pair[1]], overlaps[pair].paths, asked), now
        )
        sent.append((message_id, recipient))
        for key in pair_keys:
            record_signal_post(conn, key, message_id, now)
    return sent


def map_overlap_to_text(a: sqlite3.Row, b: sqlite3.Row, paths: tuple[str, ...], asked: list[str]) -> str:
    shown = ", ".join(_cut_path(path) for path in paths[:OVERLAP_PATHS_SHOWN])
    more = f", +{len(paths) - OVERLAP_PATHS_SHOWN} more" if len(paths) > OVERLAP_PATHS_SHOWN else ""
    ask = ": stack one on the other, or say why they are independent." if asked else ". No Related line is needed now."
    return (
        f"{a['url']} ({_cut_title(str(a['title']))}) and {b['url']} "
        f"({_cut_title(str(b['title']))}) change the same files ({shown}{more})"
        + ask
        + "".join(f" {url} needs a line 'Related: #N — stacked | independent because …'." for url in asked)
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


def list_gates(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, overlaps: dict[tuple[str, str], Overlap]
) -> list[str]:
    """What keeps a PR ready on GitHub out of the owner's review order, as the queue page holds it there: CI not green,
    the review bot's block or no review of the head, no doc, a review missing, no video, no How-used section, no Related
    line."""
    if map_row_to_group(row, config)[0] != WAITING_FOR_YOU:
        return []
    wait = find_review_wait(conn, config, row)
    gaps = [
        gap
        for gap in (
            map_row_to_reviews_gap(row, config),
            map_row_to_video_gap(row, config),
            map_row_to_usage_gap(row),
            map_row_to_related_gap(row, overlaps),
        )
        if gap
    ]
    if wait is None and not gaps:
        return []
    if map_row_to_threads_to_resolve(conn, config, row) and is_resolving_all_that_is_left(row):
        return []
    gates = [*(wait.reason.split("; ") if wait else []), *gaps]
    return [g if len(g) <= GATE_WORDS_MAX_CHARS else g[: GATE_WORDS_MAX_CHARS - 1] + "…" for g in gates]


def tell_open_gates(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Each gate is timed from the poll that first found it, and forgotten once it clears or changes words; with
    review_gate_reminders its owner hears of it again after 4 h and then at most once per 24 h. A PR that lacks only
    lines in its description is timed from when nothing else held it: every 2 h, and its lead once after 4 h."""
    if not (config.review_gate_reminders or config.review_gate_list):
        # Times kept from before a key was off would be wrong once it is on again.
        conn.executemany(
            "DELETE FROM signal_posts WHERE substr(key, 1, ?) = ?",
            [(len(prefix), prefix) for prefix in (GATE_SEEN_KEY, GATE_TOLD_KEY, GATE_FORMAL_KEY, GATE_LEAD_KEY)],
        )
        return []
    rows = conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall()
    overlaps = map_rows_to_overlaps(rows, config)
    by_ref = {str(r["ref"]): r for r in rows}
    gates_by_ref = {ref: list_gates(conn, config, row, overlaps) for ref, row in by_ref.items()}
    gates = {f"{ref}|{gate}" for ref, found in gates_by_ref.items() for gate in found}
    formal = {
        ref: found
        for ref, found in gates_by_ref.items()
        if found and set(found) <= {map_row_to_usage_gap(by_ref[ref]), map_row_to_related_gap(by_ref[ref], overlaps)}
    }
    seen = _load_signal_times(conn, GATE_SEEN_KEY)
    told = _load_signal_times(conn, GATE_TOLD_KEY)
    formal_seen = _load_signal_times(conn, GATE_FORMAL_KEY)
    lead_told = _load_signal_times(conn, GATE_LEAD_KEY)
    gone = [f"{GATE_SEEN_KEY}{g}" for g in seen.keys() - gates] + [f"{GATE_TOLD_KEY}{g}" for g in told.keys() - gates]
    gone += [f"{GATE_LEAD_KEY}{g}" for g in lead_told.keys() - gates]
    gone += [f"{GATE_FORMAL_KEY}{ref}" for ref in formal_seen.keys() - formal.keys()]
    conn.executemany("DELETE FROM signal_posts WHERE key = ?", [(key,) for key in gone])
    conn.executemany(
        "INSERT INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)",
        [(f"{GATE_SEEN_KEY}{g}", now) for g in gates - seen.keys()]
        + [(f"{GATE_FORMAL_KEY}{ref}", now) for ref in formal.keys() - formal_seen.keys()],
    )
    if not config.review_gate_reminders:
        return []
    held_since = {g: seen.get(g, now) for g in gates if g.split("|", 1)[0] not in formal}
    formal_since = {ref: formal_seen.get(ref, now) for ref in formal}
    return [
        *_remind_owners_of_gates(conn, config, by_ref, held_since, told, now),
        *_remind_of_missing_lines(conn, config, by_ref, overlaps, formal, formal_since, told, lead_told, now),
    ]


def _load_signal_times(conn: sqlite3.Connection, prefix: str) -> dict[str, int]:
    return {
        str(r["key"]).removeprefix(prefix): int(r["posted_at"])
        for r in conn.execute(
            "SELECT key, posted_at FROM signal_posts WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        )
    }


def _remind_owners_of_gates(
    conn: sqlite3.Connection,
    config: Config,
    by_ref: dict[str, sqlite3.Row],
    since: dict[str, int],
    told: dict[str, int],
    now: int,
) -> list[tuple[int, Recipient]]:
    """One message per owner per poll, a line per PR with its gates due."""
    due_by_ref: dict[str, list[str]] = {}
    for gate, at in since.items():
        last = told.get(gate)
        if now - at >= GATE_REMIND_AFTER_MS and (last is None or now - last >= GATE_REMIND_EVERY_MS):
            due_by_ref.setdefault(gate.split("|", 1)[0], []).append(gate)
    due: dict[tuple[str, str], tuple[Owner, list[tuple[list[str], str]]]] = {}
    for ref, gates in due_by_ref.items():
        row = by_ref[ref]
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        held = "; ".join(f"{g.split('|', 1)[1]}, {convert_ms_to_age(now - since[g])}" for g in gates)
        line = f"- {row['url']} ({_cut_title(str(row['title']))}): {held}"
        due.setdefault((owner.handle, owner.conversation_id), (owner, []))[1].append((gates, line))
    sent: list[tuple[int, Recipient]] = []
    for owner, prs in due.values():
        head = (
            f"Ready on GitHub but still out of {config.owner_name}'s review order; clear what holds each and it gets "
            "a place. bridge reminds you once a day while it stays:"
        )
        text, shown = _fit_lines(head, [line for _, line in prs], "more in the next message")
        message_id, recipient = tell_owner(conn, owner, text, now)
        sent.append((message_id, recipient))
        # What did not fit is told on the next poll.
        for gates, _ in prs[:shown]:
            for gate in gates:
                record_signal_post(conn, f"{GATE_TOLD_KEY}{gate}", message_id, now)
    return sent


def _remind_of_missing_lines(
    conn: sqlite3.Connection,
    config: Config,
    by_ref: dict[str, sqlite3.Row],
    overlaps: dict[tuple[str, str], Overlap],
    formal: dict[str, list[str]],
    since: dict[str, int],
    told: dict[str, int],
    lead_told: dict[str, int],
    now: int,
) -> list[tuple[int, Recipient]]:
    """One message per owner or lead per poll, for the PRs that lack only lines in their description."""
    due: dict[tuple[str, str, bool], tuple[Owner, list[tuple[list[str], str]]]] = {}
    for ref, found in formal.items():
        row = by_ref[ref]
        gates = [f"{ref}|{gap}" for gap in found]
        owner_due = now - since[ref] >= FORMAL_REMIND_EVERY_MS and all(
            now - told.get(gate, 0) >= FORMAL_REMIND_EVERY_MS for gate in gates
        )
        unraised = [gate for gate in gates if gate not in lead_told]
        lead_due = now - since[ref] >= FORMAL_LEAD_AFTER_MS and bool(unraised)
        if not (owner_due or lead_due):
            continue
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        wanted = [
            f"'Related: #{n} — independent because …' (or 'Related: #{n} — stacked …')"
            for n in (other.rpartition("#")[2] for other in list_refs_lacking_related_line(row, overlaps))
        ]
        if map_row_to_usage_gap(row):
            wanted.append("a section headed '## How this will be used'")
        line = f"- {row['url']} ({_cut_title(str(row['title']))}): add {' and '.join(wanted)}"
        if owner_due:
            due.setdefault((owner.handle, owner.conversation_id, False), (owner, []))[1].append((gates, line))
        lead = find_lead_above(conn, config, owner) if lead_due else None
        if lead is not None and lead.conversation_id != owner.conversation_id:
            entry = due.setdefault((lead.handle, lead.conversation_id, True), (lead, []))
            entry[1].append((unraised, f"{line}; owner {owner.handle}"))
    sent: list[tuple[int, Recipient]] = []
    for (_, _, for_lead), (addressee, prs) in due.items():
        head = (
            f"Ready in every other way, missing only the text named below for 4 h, so still out of "
            f"{config.owner_name}'s review order. You are told this once:"
            if for_lead
            else f"Ready in every other way: the text named below is the only thing missing from the description, and "
            f"the PR stays out of {config.owner_name}'s review order until it is there. Reminded every 2 h:"
        )
        text, shown = _fit_lines(head, [line for _, line in prs], "more in the next message")
        message_id, recipient = tell_owner(conn, addressee, text, now)
        sent.append((message_id, recipient))
        for gates, _ in prs[:shown]:
            for gate in gates:
                record_signal_post(conn, f"{GATE_LEAD_KEY if for_lead else GATE_TOLD_KEY}{gate}", message_id, now)
    return sent


def tell_stale_list(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """One message a day to the assistant of what has stood still too long, a section per source that is switched on;
    none is sent while every section is empty."""
    last = conn.execute("SELECT posted_at FROM signal_posts WHERE key = ?", (STALE_LIST_KEY,)).fetchone()
    if last is not None and now - int(last["posted_at"]) < STALE_LIST_EVERY_MS:
        return []
    sections: list[tuple[str, list[str], str]] = []
    if config.review_gate_list:
        sections.append(
            (
                f"PRs ready on GitHub but held out of {config.owner_name}'s review order for over 24 h:",
                list_old_gate_lines(conn, config, now),
                "more: guild review list shows every one",
            )
        )
        sections.append(
            (
                "PRs waiting over 24 h on a colleague to re-review a changes request we answered:",
                list_old_rereview_lines(conn, config, now),
                "more: guild review list shows every one",
            )
        )
    if config.issue_stale_list:
        sections.append(
            (
                "Your issues In Progress with no change in Linear for 7 days and no PR found naming them:",
                list_stale_issue_lines(conn, now),
                "more, each newer than those above",
            )
        )
    if config.ask_stale_list:
        sections.append(
            (
                "Asks with no note or state change for 3 days:",
                list_stale_ask_lines(conn, config, now),
                "more: guild ask list shows every one",
            )
        )
    found = [section for section in sections if section[1]]
    if not found:
        return []
    # Each section gets an equal share, so a long one cannot hide the others.
    share = (BODY_MAX_CHARS - len(found) + 1) // len(found)
    text = "\n".join(_fit_lines(head, lines, rest, share)[0] for head, lines, rest in found)
    try:
        message_id, recipient = send_to_handle(conn, config.assistant_handle, text, now)
    except (AddressError, MessageStateError) as exc:
        print(f"stale list: not sent: {exc}", flush=True)
        return []
    record_signal_post(conn, STALE_LIST_KEY, message_id, now)
    return [(message_id, recipient)]


def list_old_gate_lines(conn: sqlite3.Connection, config: Config, now: int) -> list[str]:
    """A line per PR with a gate tell_open_gates has timed for over 24 h: its gates, their ages and its owner."""
    old: dict[str, list[str]] = {}
    for gate, at in sorted(_load_signal_times(conn, GATE_SEEN_KEY).items(), key=lambda item: item[1]):
        if now - at >= GATE_LISTED_AFTER_MS:
            ref, words = gate.split("|", 1)
            old.setdefault(ref, []).append(f"{words}, {convert_ms_to_age(now - at)}")
    lines: list[str] = []
    for ref, gates in old.items():
        row = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (ref,)).fetchone()
        if row is None:
            continue
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        lines.append(f"- {row['url']}, owner {owner.handle if owner else 'none'}: " + "; ".join(gates))
    return lines


def list_old_rereview_lines(conn: sqlite3.Connection, config: Config, now: int) -> list[str]:
    """A line per open PR that waits over 24 h on a colleague to re-review: who, since when, and its owner."""
    lines: list[str] = []
    for row in conn.execute(
        "SELECT * FROM review_prs WHERE closed_at IS NULL AND draft = 0 AND changes_requested_by != '[]' "
        "AND merge_path IS NOT ? ORDER BY first_seen_at",
        (READY,),
    ).fetchall():
        since = {
            login: at
            for login, at in find_rereview_since(conn, config, row).items()
            if now - at >= GATE_LISTED_AFTER_MS
        }
        if not since:
            continue
        owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
        lines.append(
            f"- {row['url']} ({_cut_title(str(row['title']))}), owner {owner.handle if owner else 'none'}: "
            f"{map_logins_to_rereview_text(since)}, {convert_ms_to_age(now - min(since.values()))}"
        )
    return lines


def _fit_lines(head: str, lines: list[str], rest: str, limit: int = BODY_MAX_CHARS) -> tuple[str, int]:
    """The head and, each cut to a line's limit, as many lines as fit `limit`, the rest counted with what happens to
    them; and how many lines it shows. The cut leaves room for the head, one line and the count."""
    longest = min(NOTICE_LINE_MAX_CHARS, limit - len(head) - len(rest) - 20)
    lines = [line if len(line) <= longest else line[: longest - 1] + "…" for line in lines]
    shown = 0
    while shown < len(lines):
        hidden = len(lines) - shown - 1
        more = f"\n…and {hidden} {rest}" if hidden else ""
        if len("\n".join([head, *lines[: shown + 1]])) + len(more) > limit:
            break
        shown += 1
    hidden = len(lines) - shown
    return "\n".join([head, *lines[:shown]]) + (f"\n…and {hidden} {rest}" if hidden else ""), shown


def tell_stale_drafts(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """A GitHub draft GitHub has seen no change to (a push, a comment, an edit) for 7 days: its owner's lead, or the
    owner with no live lead above it, hears once per head, in one message per lead per poll. A draft marked ready is
    forgotten. As the ask to mark drafts ready, a backport or a draft the owner reviewed is left alone."""
    if not config.review_stale_drafts:
        return []
    due: dict[tuple[str, str], tuple[Owner, list[tuple[str, str]]]] = {}
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL").fetchall():
        ref = str(row["ref"])
        prefix = f"{STALE_DRAFT_KEY}{ref}|"
        key = f"{prefix}{row['head_oid']}" if row["draft"] else ""
        conn.execute("DELETE FROM signal_posts WHERE substr(key, 1, ?) = ? AND key != ?", (len(prefix), prefix, key))
        if not row["draft"] or row["reviewed_at"] or is_backport_base(config.backport_bases, str(row["base"])):
            continue
        touched_at = map_iso_to_ms(row["updated_at"]) or int(row["first_seen_at"])
        if (
            now - touched_at < STALE_DRAFT_AFTER_MS
            or now - int(row["fetched_at"]) > STALE_DRAFT_READ_WITHIN_MS
            or conn.execute("SELECT 1 FROM signal_posts WHERE key = ?", (key,)).fetchone()
        ):
            continue
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        lead = None if owner is None else find_lead_above(conn, config, owner) or owner
        if lead is None:
            continue
        line = f"{row['url']} ({_cut_title(str(row['title']))}): {convert_ms_to_age(now - touched_at)}"
        due.setdefault((lead.handle, lead.conversation_id), (lead, []))[1].append((key, line))
    sent: list[tuple[int, Recipient]] = []
    for lead, drafts in due.values():
        head = (
            "These GitHub drafts have had no push, comment or edit for 7 days or more. Finish each and mark it ready "
            "(gh pr ready <url>), or close it with a one-line reason:"
        )
        text, shown = _fit_lines(head, [f"- {line}" for _, line in drafts], "more in the next message")
        message_id, recipient = tell_owner(conn, lead, text, now)
        sent.append((message_id, recipient))
        # What did not fit is told on the next poll.
        for key, _ in drafts[:shown]:
            record_signal_post(conn, key, message_id, now)
    return sent


def tell_aged_drafts(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """A draft open for more than 14 days that waits on nothing its body or stack names: its owner's lead, or the
    owner with no live lead above it, hears, and again after 7 days, one message per lead per poll. A backport or a
    draft the owner reviewed is left alone."""
    told = _load_signal_times(conn, DRAFT_AGE_KEY)
    due: dict[tuple[str, str], tuple[Owner, list[tuple[str, str]]]] = {}
    for row in conn.execute("SELECT * FROM review_prs WHERE closed_at IS NULL AND draft").fetchall():
        ref = str(row["ref"])
        days = map_row_to_draft_days(row, now) or 0
        if (
            days <= DRAFT_AGE_TOLD_AFTER_DAYS
            or now - told.get(ref, 0) < DRAFT_AGE_TOLD_EVERY_MS
            or row["reviewed_at"]
            or is_backport_base(config.backport_bases, str(row["base"]))
            or map_row_to_dependency_blockers(row)
        ):
            continue
        owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
        lead = None if owner is None else find_lead_above(conn, config, owner) or owner
        if lead is None:
            continue
        line = f"{row['url']} ({_cut_title(str(row['title']))}): open {days} days"
        due.setdefault((lead.handle, lead.conversation_id), (lead, []))[1].append((ref, line))
    sent: list[tuple[int, Recipient]] = []
    for lead, drafts in due.values():
        head = (
            f"These drafts have been open for more than {DRAFT_AGE_TOLD_AFTER_DAYS} days and name nothing they wait "
            "for. For each: mark it ready for review (gh pr ready <url>), name what it waits for in its body ('Merge "
            "after #N'), or close it. bridge asks again in 7 days while it stays:"
        )
        text, shown = _fit_lines(head, [f"- {line}" for _, line in drafts], "more in the next message")
        message_id, recipient = tell_owner(conn, lead, text, now)
        sent.append((message_id, recipient))
        # What did not fit is told on the next poll.
        for ref, _ in drafts[:shown]:
            record_signal_post(conn, f"{DRAFT_AGE_KEY}{ref}", message_id, now)
    return sent
