import json
import os
import pwd
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from bridge.agent_prefix import CLAUDE_PREFIX
from bridge.asks import send_from_bridge
from bridge.backport import is_backport_base
from bridge.board import BODY_MAX_CHARS, Recipient, convert_item_id_to_question_ref
from bridge.config import Config, claude_command, read_overlay, state_dir
from bridge.db import now_ms, transaction
from bridge.feed import WITHDRAWN
from bridge.leads import REVIEW_DOC_SPEC, find_internal_names, find_lead_of, list_internal_names
from bridge.review_deps import PR_RE
from bridge.review_merge import store_merge_blocks
from bridge.review_notices import tell_owner
from bridge.review_owner import Owner, find_last_pusher, find_owner, map_lead_to_owner
from bridge.review_queue import COMMENT_MAX_CHARS, DO_NOT_MERGE_RE
from bridge.review_worktree import (
    DOC_SHA_CHARS,
    is_worth_preparing,
    map_doc_to_diff_key,
    map_row_to_doc_behind,
    map_row_to_doc_heads,
)
from bridge.send_gate import APPROVED_ENV, ONCE_ENV, map_call_to_digest

SEND_TOOL = "mcp__claude_ai_Slack__slack_send_message"
REVIEW_POST_MODEL = "haiku"
SEND_TIMEOUT_S = 180
SEND_ATTEMPTS = 2
CONNECTOR_RETRY_S = 20
SENDING_STALE_MS = 600_000
SENTENCE_MAX_CHARS = 300
HOLD_WHY_MAX_CHARS = 300
DESCRIPTION_MAX_WORDS = 7
NEVER_CALLED = "the send tool was never called"
LINK_UNKNOWN = "sent; its link could not be read"
ANSWER_LOST = "the send tool gave no answer, so it may not have gone out"
NO_ANSWER = "the tool gave no answer"

WAITING_SENTENCE = "waiting-sentence"
WAITING_STACK = "waiting-stack"
WAITING_DRAFT = "waiting-draft"
SENDING = "sending"
POSTED = "posted"
POSTED_NO_LINK = "posted-link-unknown"
DRY_RUN = "dry-run"
FAILED = "failed"
INTERRUPTED = "interrupted"
EXTERNAL = "external"
_PUBLISH_FILLERS = frozenset({"", "it", "this", "the", "pr", "now", "as", "is"})
_RELEASE_WAIT_RE = re.compile(
    r"\b(?:after|until|before|wait(?:s|ing)? for|до|после|жд[её]\w*|ждать)\b(?:[^.;]|\.(?=\d)){0,45}"
    r"\b(?:releas\w*|versions?|launch\w*|roll-?out|релиз\w*|верси\w*|выкатк\w*)\b"
    r"|\b\d{1,2} (?:january|february|march|april|may|june|july|august|september|october|november|december)\b"
    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december) \d{1,2}\b"
    r"|\b\d{1,2} (?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b",
    re.I,
)
_ANY_NUMBER_RE = re.compile(r"(?:#|/pull/|\bPRs?\s+)(?P<number>\d+)", re.I)
_WAITING = (None, WAITING_SENTENCE, WAITING_STACK, WAITING_DRAFT)
_DONE = (POSTED, POSTED_NO_LINK, DRY_RUN)

SLACK_MESSAGE_LINK = re.compile(r"https://[\w.-]+\.slack\.com/archives/[A-Z0-9]+/p\d+[^\s\"'<>)\]\\]*")


class ReviewError(Exception):
    pass


@dataclass(frozen=True)
class SendOutcome:
    state: str
    link: str | None
    detail: str | None


def map_pr_to_slack_text(url: str, description: str, direct: bool, mention_ids: list[str], comment: str = "") -> str:
    """'<link> - <description> - direct', then the people the owner picked and their comment to them. No agent prefix:
    in the review channel the post is the owner's."""
    text = f"{url} - {' '.join(description.split())}" + (" - direct" if direct else "")
    if not mention_ids:
        return text
    return text + "".join(f" <@{slack_id}>" for slack_id in mention_ids) + (f" {comment}" if comment else "")


def map_typed_comment_to_slack(text: str, people: dict[str, str]) -> str:
    """Unescaped on purpose: the owner is its only author, so links and <@U…> they type render as Slack renders them.
    A typed @name of someone in the picker becomes a real mention; any other @word stays as typed."""
    comment = text.replace("\r\n", "\n").strip()
    if len(comment) > COMMENT_MAX_CHARS:
        raise ReviewError(f"the comment is {len(comment)} characters; at most {COMMENT_MAX_CHARS}")
    if not people:
        return comment
    ids = {name.casefold(): slack_id for name, slack_id in people.items()}
    names = "|".join(re.escape(name) for name in sorted(people, key=len, reverse=True))

    def map_match_to_mention(match: re.Match[str]) -> str:
        slack_id = ids.get(match.group(1).casefold())
        return f"<@{slack_id}>" if slack_id else match.group(0)

    # Only a standalone @name: inside a link, an address or <@U…> it is part of something else.
    return re.sub(rf"(?<![^\s(\[\"'])@({names})(?!\w)", map_match_to_mention, comment, flags=re.IGNORECASE)


def is_short_description(text: str) -> bool:
    return 0 < len(text.split()) <= DESCRIPTION_MAX_WORDS


def is_published_elsewhere(row: sqlite3.Row) -> bool:
    """Only a known post. Reviewers on a PR do not count: whether it goes to Slack is the owner's call."""
    return row["post_state"] == EXTERNAL


def refuse_backport_post(conn: sqlite3.Connection, config: Config, ref: str) -> None:
    row = conn.execute("SELECT base FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    if row is not None and is_backport_base(config.backport_bases, str(row["base"])):
        raise ReviewError("a backport gets no Slack post: its lead merges it")


def record_publish(
    conn: sqlite3.Connection,
    config: Config,
    ref: str,
    by: str,
    now: int,
    direct: bool = False,
    mention_ids: tuple[str, ...] = (),
    comment: str = "",
) -> None:
    """The owner's "done reviewing": it stands whatever happens to the post after it. On a draft it also marks it ready;
    bridge leaves the PR on GitHub to its owner, who is told once the post is out. What they picked in the form shapes
    the post until it is sent."""
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ? AND closed_at IS NULL", (ref,)).fetchone()
    if row is None:
        raise ReviewError(f"{ref} is not an open PR in the queue")
    if is_published_elsewhere(row):
        raise ReviewError("already published")
    if row["post_state"] in _WAITING:
        record_post_choice(conn, ref, direct, mention_ids, comment)
    if row["reviewed_at"] is None:
        _record_owner_review(conn, config, row, by, now, str(row["head_oid"]))


def _record_owner_review(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, by: str, at: int, head_oid: str
) -> None:
    conn.execute(
        "UPDATE review_prs SET reviewed_at = ?, reviewed_by = ?, reviewed_oid = ? WHERE ref = ?",
        (at, by, head_oid, row["ref"]),
    )
    if row["draft"]:
        _set_ready(conn, str(row["ref"]), by, at)
    store_merge_blocks(conn, config)


def record_post_choice(
    conn: sqlite3.Connection, ref: str, direct: bool, mention_ids: tuple[str, ...], comment: str = ""
) -> None:
    """A comment speaks to the people mentioned, so without them it is dropped."""
    conn.execute(
        "UPDATE review_prs SET post_direct = ?, post_mentions = ?, post_comment = ? WHERE ref = ?",
        (int(direct), json.dumps(list(mention_ids)), (comment or None) if mention_ids else None, ref),
    )


def _set_ready(conn: sqlite3.Connection, ref: str, by: str, now: int) -> None:
    conn.execute(
        "UPDATE review_prs SET ready_at = coalesce(ready_at, ?), ready_by = coalesce(ready_by, ?) WHERE ref = ?",
        (now, by, ref),
    )


def record_sentence(conn: sqlite3.Connection, config: Config, ref: str, sentence: str, by: str, now: int) -> None:
    row = conn.execute("SELECT title FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    if row is None:
        raise ReviewError(f"{ref} is not in the queue")
    text = " ".join(sentence.split())
    if text.startswith(CLAUDE_PREFIX.split()[0]):
        raise ReviewError(f"no '{CLAUDE_PREFIX}' on Slack: the post is {config.owner_name}'s")
    if not is_short_description(text) or len(text) > SENTENCE_MAX_CHARS:
        raise ReviewError(
            f"at most {DESCRIPTION_MAX_WORDS} words, as {config.review_channel_name} shows '<link> - <description>'; "
            f"this has {len(text.split())}"
        )
    if text.casefold().rstrip(".") == " ".join(str(row["title"]).split()).casefold():
        raise ReviewError("the post already shows the title; say what bigger project this PR serves")
    names = list_internal_names(conn, config)
    if found := find_internal_names(text, names):
        raise ReviewError(
            f"colleagues read this post, so it names nothing of ours: not {', '.join(found)} "
            f"(none of {', '.join(names)})"
        )
    conn.execute(
        "UPDATE review_prs SET sentence = ?, sentence_by = ?, sentence_at = ? WHERE ref = ?", (text, by, now, ref)
    )


def record_published_elsewhere(
    conn: sqlite3.Connection, config: Config, ref: str, link: str, now: int, decision: int | None = None
) -> None:
    """The post is no one's word in particular; with `decision`, the owner's answer on that card is their Publish."""
    if decision is not None:
        _record_publish_by_decision(conn, config, ref, decision)
    cursor = conn.execute(
        "UPDATE review_prs SET post_state = ?, post_link = ?, post_at = ?, post_detail = NULL WHERE ref = ?",
        (EXTERNAL, link, now, ref),
    )
    if cursor.rowcount == 0:
        raise ReviewError(f"{ref} is not in the queue")
    store_merge_blocks(conn, config)


def _record_publish_by_decision(conn: sqlite3.Connection, config: Config, ref: str, decision: int) -> None:
    """Dated by the answer, so an older one ends no hold and commits pushed after it show as after the review."""
    card_ref = convert_item_id_to_question_ref(decision)
    refuse_backport_post(conn, config, ref)
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ? AND closed_at IS NULL", (ref,)).fetchone()
    if row is None:
        raise ReviewError(f"{ref} is not an open PR in the queue")
    answered_at = _check_publish_decision(conn, config, row, decision)
    if row["held_at"] is not None and answered_at < int(row["held_at"]):
        raise ReviewError(f"the answer on {card_ref} is older than the hold on {ref}")
    head = conn.execute(
        "SELECT oid FROM review_heads WHERE ref = ? AND committed_at <= ? ORDER BY committed_at DESC LIMIT 1",
        (ref, answered_at),
    ).fetchone()
    if head is None:
        raise ReviewError(f"{ref} has no commit from before the answer on {card_ref}")
    # A newer answer is the owner's word again: it ends a hold put on after their first Publish.
    if row["reviewed_at"] is None or int(row["reviewed_at"]) < answered_at:
        _record_owner_review(conn, config, row, config.user_alias or "user", answered_at, str(head["oid"]))


def _check_publish_decision(conn: sqlite3.Connection, config: Config, row: sqlite3.Row, decision: int) -> int:
    """When the owner answered this card with a plain yes to publishing this one PR; anything else is refused."""
    card_ref = convert_item_id_to_question_ref(decision)
    card = conn.execute("SELECT * FROM user_items WHERE id = ? AND source = 'agent'", (decision,)).fetchone()
    if card is None or card["kind"] != "decision":
        raise ReviewError(f"{card_ref} is not a decision card")
    if card["resolved_why"] == WITHDRAWN:
        raise ReviewError(f"{card_ref} was withdrawn")
    if card["answer"] is None or card["answered_at"] is None:
        raise ReviewError(f"{card_ref} has no answer from {config.owner_name}")
    if card["answered_by"] is not None:
        raise ReviewError(f"the answer on {card_ref} was relayed by {card['answered_by']}, not given on the card")
    links: list[dict[str, str]] = json.loads(str(card["links"] or "[]"))
    answer = str(card["answer"]).strip()
    options: list[str] = json.loads(str(card["options"] or "[]"))
    said = [str(card["text"]), str(card["body"] or ""), answer, *options]
    text = "\n".join([*said, *(f"{k['label']} {k['url']}" for k in links)])
    if others := _list_other_prs(conn, text, row):
        raise ReviewError(f"{card_ref} names another PR than {row['ref']}: {', '.join(others)}")
    if not any(_is_ref_named(conn, m.group(), str(row["ref"])) for m in PR_RE.finditer(text)):
        raise ReviewError(f"{card_ref} does not name {row['ref']} by link or number")
    if answer not in options:
        raise ReviewError(f"the answer {answer!r} is not one of the card's options")
    if not _is_publish_answer(answer, config.publish_answer_words):
        raise ReviewError(f"the answer {answer!r} does not say to publish now (publish_answer_words)")
    return int(card["answered_at"])


def _list_other_prs(conn: sqlite3.Connection, text: str, row: sqlite3.Row) -> list[str]:
    """Every number written like a PR's counts, a card's own Q#N too: a card that may be about two PRs is refused."""
    queued = {str(r[0]).casefold() for r in conn.execute("SELECT DISTINCT repo FROM review_prs")}
    others = [m.group() for m in _ANY_NUMBER_RE.finditer(text) if int(m["number"]) != int(row["number"])]
    for match in PR_RE.finditer(text):
        owner, name = match["url_owner"] or match["owner"], (match["url_repo"] or match["repo"] or "").casefold()
        # People drop the org's prefix: 'infra#36' for acme-infra.
        short = {r for r in queued if r.endswith((f"/{name}", f"-{name}"))}
        repos = {f"{owner}/{name}".casefold()} if owner else short
        if name and repos != {str(row["repo"]).casefold()}:
            others.append(match.group())
    return list(dict.fromkeys(others))


def _is_ref_named(conn: sqlite3.Connection, mention: str, ref: str) -> bool:
    try:
        return map_arg_to_ref(conn, mention) == ref
    except ReviewError:
        return False


def _is_publish_answer(answer: str, publish_words: tuple[str, ...]) -> bool:
    """Only words known to add nothing may follow the publish word: 'Publish tomorrow' and 'Publish, but not yet'
    start with it too, in any language."""
    first, *rest = (word.strip(".,!:").casefold() for word in PR_RE.sub("", answer).split() or [""])
    return first in {word.casefold() for word in publish_words} and set(rest) <= _PUBLISH_FILLERS


def record_hold(
    conn: sqlite3.Connection, config: Config, ref: str, why: str, by: str, now: int, breaks: str = ""
) -> None:
    """Its lead keeps it for the owner's own review, a published PR too: bridge refuses its merge, the automatic one
    and the Merge button's too, until the owner comments, reviews or publishes it after the hold, or it is lifted.
    Holding it again only changes why."""
    text = " ".join(why.split())
    if not text:
        raise ReviewError(f"say why {config.owner_name} reviews it")
    if breaks := " ".join(breaks.split()):
        text = f"{text} (merged now, it breaks: {breaks})"
    elif _RELEASE_WAIT_RE.search(text):
        raise ReviewError(
            "a release or a date holds no merge: merge it; if half a feature would break the app, put it behind a flag "
            'or a stub; if something really breaks, say it with --breaks "<what breaks>"'
        )
    if len(text) > HOLD_WHY_MAX_CHARS:
        raise ReviewError(f"at most {HOLD_WHY_MAX_CHARS} characters; this has {len(text)}")
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ? AND closed_at IS NULL", (ref,)).fetchone()
    if row is None:
        raise ReviewError(f"{ref} is not an open PR in the queue")
    if row["draft"]:
        raise ReviewError(f"a draft waits for {config.owner_name} only once ready: gh pr ready first, then hold it")
    # Told again once the hold ends, so its lead learns it may merge.
    conn.execute(
        """
        UPDATE review_prs SET held_at = coalesce(held_at, ?), held_by = ?, held_why = ?, merge_told_at = NULL
        WHERE ref = ?
        """,
        (now, by, text, ref),
    )
    store_merge_blocks(conn, config)


def record_unhold(conn: sqlite3.Connection, config: Config, ref: str) -> None:
    cursor = conn.execute(
        "UPDATE review_prs SET held_at = NULL, held_by = NULL, held_why = NULL WHERE ref = ? AND held_at IS NOT NULL",
        (ref,),
    )
    if cursor.rowcount == 0:
        raise ReviewError(f"{ref} is not held")
    store_merge_blocks(conn, config)


def reopen_unsent_post(conn: sqlite3.Connection, ref: str) -> None:
    """By a person: after looking in the channel when a sender stopped, or to send for real what a dry run logged.
    A post that reached the send tool is never reopened, whatever became of its link."""
    cursor = conn.execute(
        "UPDATE review_prs SET post_state = NULL, post_detail = NULL WHERE ref = ? AND post_state IN (?, ?)",
        (ref, INTERRUPTED, DRY_RUN),
    )
    if cursor.rowcount == 0:
        raise ReviewError(f"{ref} has no stopped or dry-run post")


def retry_failed_post(conn: sqlite3.Connection, ref: str) -> None:
    cursor = conn.execute(
        "UPDATE review_prs SET post_state = NULL, post_detail = NULL WHERE ref = ? AND post_state = ?", (ref, FAILED)
    )
    if cursor.rowcount == 0:
        raise ReviewError("nothing to retry on this PR")


def advance_posts(conn: sqlite3.Connection, config: Config, now: int) -> tuple[list[str], list[tuple[int, Recipient]]]:
    """(refs claimed for sending, owners to tell). Each ref is claimed here, once, before any sender starts."""
    to_send: list[str] = []
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        """
        SELECT * FROM review_prs
        WHERE closed_at IS NULL AND (reviewed_at IS NOT NULL OR (post_state = 'external' AND post_link IS NOT NULL))
        """
    ).fetchall():
        ref, state = str(row["ref"]), row["post_state"]
        # Published before it was known as a backport: the post stays where it stopped.
        if is_backport_base(config.backport_bases, str(row["base"])):
            continue
        if state == SENDING and now - int(row["post_started_at"] or 0) > SENDING_STALE_MS:
            _set_post(conn, ref, INTERRUPTED, "the sender stopped; look in the channel before posting again")
        elif state in _WAITING:
            next_state = map_row_to_post_step(conn, config, row)
            if next_state == SENDING:
                conn.execute(
                    "UPDATE review_prs SET post_state = ?, post_started_at = ?, post_detail = NULL WHERE ref = ?",
                    (SENDING, now, ref),
                )
                to_send.append(ref)
            else:
                _set_post(conn, ref, next_state, None)
                if next_state == WAITING_SENTENCE and row["sentence_asked_at"] is None:
                    told.extend(_ask_for_sentence(conn, config, row, now))
        elif (
            (state in _DONE or (state == EXTERNAL and row["post_link"]))
            and row["reviewers_told_at"] is None
            and row["others_reviewed"] is not None
            and row["post_seen_at"] is None
            and (row["draft"] or has_no_reviewers(row) or row["post_direct"])
        ):
            told.extend(_tell_published(conn, config, row, now))
    return to_send, told


def has_no_reviewers(row: sqlite3.Row) -> bool:
    """A person who reviewed is no longer listed as requested on GitHub."""
    return not row["requested"] and not row["others_reviewed"]


def map_row_to_post_step(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> str:
    if is_published_elsewhere(row):
        return EXTERNAL
    if row["draft"] and not row["ready_at"]:
        return WAITING_DRAFT
    if not row["sentence"] or not is_short_description(str(row["sentence"])):
        return WAITING_SENTENCE
    if find_unposted_parent(conn, config, row) is not None:
        return WAITING_STACK
    return SENDING


def find_unposted_parent(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> sqlite3.Row | None:
    """The open PR this one is stacked on, while its post is not out: the channel reads a stack bottom-up. A parent
    bridge does not track holds nothing; a parent's dry run counts only while sending is off."""
    if not row["stack_parent"]:
        return None
    parent = conn.execute(
        "SELECT * FROM review_prs WHERE ref = ? AND closed_at IS NULL", (row["stack_parent"],)
    ).fetchone()
    out = (POSTED, POSTED_NO_LINK, DRY_RUN) if config.review_post_dry_run else (POSTED, POSTED_NO_LINK)
    if parent is None or parent["post_state"] in out or is_published_elsewhere(parent):
        return None
    return parent


def _set_post(conn: sqlite3.Connection, ref: str, state: str, detail: str | None) -> None:
    conn.execute("UPDATE review_prs SET post_state = ?, post_detail = ? WHERE ref = ?", (state, detail, ref))


def _ask_for_sentence(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, now: int
) -> list[tuple[int, Recipient]]:
    owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
    if owner is None:
        return []
    conn.execute("UPDATE review_prs SET sentence_asked_at = ? WHERE ref = ?", (now, row["ref"]))
    text = (
        f"{config.owner_name_at_start} is done reviewing {row['url']} ({row['title']}) and pressed Publish, which is "
        f"{config.owner_name}'s go-ahead for its {config.review_channel_name} post; it waits only for you. "
        f"Give its description, at most {DESCRIPTION_MAX_WORDS} "
        "words, what it does, not its title and "
        f'with no agent prefix: guild review sentence {row["repo"]}#{row["number"]} "…"'
    )
    return [tell_owner(conn, owner, text, now)]


def _tell_published(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, now: int
) -> list[tuple[int, Recipient]]:
    owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
    if owner is None:
        return []
    conn.execute("UPDATE review_prs SET reviewers_told_at = ? WHERE ref = ?", (now, row["ref"]))
    return [tell_owner(conn, owner, map_row_to_published_text(row, config.owner_name_at_start), now)]


def map_row_to_published_text(row: sqlite3.Row, owner_at_start: str) -> str:
    """Workers hold marking a PR ready as needing the owner's permission, so the message must say their click gave
    it. It gives none to request a review: the owner names who reviews."""
    url = row["url"]
    where = row["post_link"] or "in the review channel"
    no_request = (
        (f"{owner_at_start} sent it direct: it needs an approval, not a review. " if row["post_direct"] else "")
        + f"{owner_at_start} names who reviews: request no reviewer and ping nobody without their direct words for "
        "this PR."
    )
    mark = "mark it ready on GitHub"
    if not row["reviewed_at"]:
        ready = f" Now {mark}, right away, because the post already links there." if row["draft"] else ""
        return f"{url} is published ({where}).{ready} {no_request}"
    dry_run = row["post_state"] == DRY_RUN
    head = f"{owner_at_start} pressed Publish on {url}" + (
        ". This was a dry run: nothing went to Slack." if dry_run else f" and the Slack post is out ({where})."
    )
    if not row["draft"]:
        return f"{head} {no_request}"
    right_away = "" if dry_run else ": do it right away, because the post already links there"
    return (
        f"{head} {owner_at_start}'s click is the permission to {mark}, so do not stop to ask again{right_away}. "
        f"{no_request}"
    )


DOC_HEAD_RULE = (
    'Put <meta name="pr-head" content="<full sha of the PR head it describes>"> in its <head>: bridge shows the doc as '
    "current while that equals the PR's head or later commits change only comments and docs, and asks you to update "
    "it after each other push."
)
TITLE_SLOT = "\x00"


def fit_title(text: str, title: str) -> str:
    """Puts the title where TITLE_SLOT is, cut to what the message limit leaves: a message too long to send would roll
    back every review step of the poll, again each poll."""
    room = BODY_MAX_CHARS - len(text) + len(TITLE_SLOT)
    short = title if len(title) <= room else title[: max(room - 1, 0)].rstrip() + "…"
    return text.replace(TITLE_SLOT, short[: max(room, 0)])[:BODY_MAX_CHARS]


DOC_REVIEWS_RULE = (
    "Name each review that ran in the doc's Checks list, with its open findings, each outcome (`bridge` skill)."
)
"""The generic text of the doc-reviews overlay slot, the reviews this install wants before the owner's queue."""
DOC_UPDATE_EVERY_MS = 15 * 60_000
DOC_ESCALATE_AFTER_MS = 3_600_000


def ask_for_doc_updates(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """One request per new head of a PR whose doc is behind it, at most one every 15 minutes, so a run of pushes
    asks once for where it ended. It goes to whoever pushed last, as the PR's recorded owner may be another lead than
    the one whose session wrote the change; to the owner when no pusher is known."""
    told: list[tuple[int, Recipient]] = []
    poll = conn.execute("SELECT ok_at FROM review_poll WHERE id = 1").fetchone()
    read_at = poll["ok_at"] if poll else None
    for row in conn.execute(
        """
        SELECT * FROM review_prs WHERE closed_at IS NULL AND doc_file IS NOT NULL
        AND (doc_update_for IS NULL OR doc_update_for != head_oid) AND (doc_update_at IS NULL OR doc_update_at <= ?)
        """,
        (now - DOC_UPDATE_EVERY_MS,),
    ).fetchall():
        at, current = map_row_to_doc_heads(row)
        if current or not is_worth_preparing(row, config, now):
            continue
        if read_at is not None and row["doc_at"] is not None and row["doc_at"] > read_at:
            # Registered after bridge last read GitHub: it may describe a push bridge has not seen yet.
            continue
        if row["doc_diff_for"] != map_doc_to_diff_key(at, str(row["head_oid"])):
            # The poll has not compared the two yet, and a push of only comments leaves the doc current.
            continue
        owner = find_last_pusher(conn, config, str(row["repo"]), str(row["head"])) or find_owner(
            conn, config, str(row["ref"]), str(row["repo"]), str(row["head"])
        )
        if owner is None:
            continue
        conn.execute(
            """
            UPDATE review_prs SET doc_update_for = ?, doc_update_at = ?, doc_update_to = ?,
                doc_update_first_at = coalesce(doc_update_first_at, ?)
            WHERE ref = ?
            """,
            (row["head_oid"], now, owner.handle, now, row["ref"]),
        )
        name = f"{row['repo']}#{row['number']}"
        text = (
            f"{row['url']} ({row['title']}) moved to {str(row['head_oid'])[:DOC_SHA_CHARS]}, and "
            f"{config.owner_name}'s review doc is at {at[:DOC_SHA_CHARS] or 'an unknown commit'}. Update it for what "
            f"changed, as {REVIEW_DOC_SPEC} lays out; {config.owner_name} has not reviewed it yet, so no Changes since "
            f"the last review section. {DOC_HEAD_RULE} Keep its Checks list current. Then register it again, which "
            f"checks the section order and Where to look: guild review doc {name} /path/file.html."
        )
        told.append(tell_owner(conn, owner, text, now))
    return told


def tell_assistant_of_stale_docs(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Once per registered doc: still behind an hour after its first update request, the assistant hears which PR,
    who was asked and when. Not told while unreachable, so the next round tries again. A doc current again, as after
    a push that undid the code, ends that wait: a later push starts a new hour."""
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        """
        SELECT * FROM review_prs WHERE closed_at IS NULL AND doc_file IS NOT NULL AND doc_escalated_at IS NULL
        AND doc_update_first_at IS NOT NULL
        """
    ).fetchall():
        at, current = map_row_to_doc_heads(row)
        if current:
            conn.execute("UPDATE review_prs SET doc_update_first_at = NULL WHERE ref = ?", (row["ref"],))
            continue
        if row["doc_diff_for"] != map_doc_to_diff_key(at, str(row["head_oid"])):
            # The poll has not compared this head yet: it may hold only comments, or undo the change.
            continue
        if int(row["doc_update_first_at"]) > now - DOC_ESCALATE_AFTER_MS or not is_worth_preparing(row, config, now):
            continue
        zone = ZoneInfo(config.work_timezone) if config.work_timezone else None
        asked = datetime.fromtimestamp(int(row["doc_update_first_at"]) / 1000, zone).strftime("%m-%d %H:%M")
        text = (
            f"{row['url']} ({row['title']}): {config.owner_name}'s review doc is still behind the PR, "
            f"{map_row_to_doc_behind(row)}. bridge first asked for a refresh at {asked}; the last ask went to "
            f"{row['doc_update_to']}. No new doc was registered since. bridge tells you once for this doc."
        )
        delivered = send_from_bridge(conn, config, config.assistant_handle, text, now)
        if delivered:
            conn.execute("UPDATE review_prs SET doc_escalated_at = ? WHERE ref = ?", (now, row["ref"]))
            told.extend(delivered)
    return told


def map_stalled_post_to_reason(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> tuple[str, str]:
    name = f"{row['repo']}#{row['number']}"
    record = f"guild review published {name} <link>"
    state = row["post_state"]
    if state == WAITING_SENTENCE:
        sentence = str(row["sentence"] or "")
        if sentence:
            why = f"its stored description has {len(sentence.split())} words, more than {DESCRIPTION_MAX_WORDS}"
        elif row["sentence_asked_at"] is not None:
            why = "it has no description yet; bridge asked its owner for one when Publish was pressed"
        else:
            why = "it has no description yet, and bridge found no live owner session to ask"
        return (
            why,
            f'its owner or you gives one: guild review sentence {name} "…" (at most {DESCRIPTION_MAX_WORDS} words)',
        )
    if state == WAITING_STACK:
        parent = find_unposted_parent(conn, config, row)
        if parent is None:
            return "it is stacked on another PR", "nothing: it goes out on bridge's next round"
        parent_state = parent["post_state"] or "not published yet"
        return (
            f"it is stacked on {parent['url']}, whose post is not out ({parent_state}), and the channel reads a "
            "stack bottom-up",
            f"get that post out first, or record a hand post of it with guild review published "
            f"{parent['repo']}#{parent['number']} <link>; this one follows by itself",
        )
    if state == WAITING_DRAFT:
        return "the PR is a draft on GitHub again", f"its owner marks it ready: gh pr ready {row['url']}"
    if state == FAILED:
        return (
            f"the send failed: {row['post_detail'] or 'no detail'}",
            f"Retry on the page, or post by hand and {record}",
        )
    return (
        "its sender stopped mid-send, so the post may or may not be in the channel",
        f"look in {config.review_channel_name}: if it is there, {record}; if not, guild review repost {name}",
    )


CLEANUP_WITHIN_MS = 7 * 24 * 3_600_000


def ask_to_clean_up(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Once a PR is merged or closed and its review worktree is gone or kept, its owner cleans up its own, and hears
    why the owner's was kept, since the row leaves the table."""
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        """
        SELECT * FROM review_prs WHERE closed_at IS NOT NULL AND closed_at > ? AND cleanup_told_at IS NULL
        AND handed_over_at IS NULL
        AND (wt_path IS NULL OR (wt_state IN ('dirty', 'failed', 'no-checkout') AND wt_at >= closed_at))
        """,
        (now - CLEANUP_WITHIN_MS,),
    ).fetchall():
        owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        conn.execute("UPDATE review_prs SET cleanup_told_at = ? WHERE ref = ?", (now, row["ref"]))
        text = (
            f"{row['url']} ({row['title']}) is merged or closed. Remove your own worktrees and local branch for it, "
            "with git worktree remove and git branch -d, never rm -rf; leave alone any with uncommitted work or "
            "commits not on the remote."
        )
        if row["wt_path"]:
            kept = row["wt_detail"] or row["wt_state"]
            text += f" {config.owner_name_at_start}'s review worktree {row['wt_path']} was kept: {kept}."
        elif row["wt_detail"]:
            text += f" From {config.owner_name}'s review worktree: {row['wt_detail']}."
        told.append(tell_owner(conn, owner, text, now))
    return told


WORK_HOURS = (9, 19)
CONFLICTING = "DIRTY"
BEHIND = "BEHIND"


def is_working_time(now: int, config: Config) -> bool:
    zone = ZoneInfo(config.work_timezone) if config.work_timezone else None
    local = datetime.fromtimestamp(now / 1000, zone)
    return local.weekday() in config.work_days and WORK_HOURS[0] <= local.hour < WORK_HOURS[1]


def ask_to_resolve_conflicts(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """On every poll in working hours (work_days in work_timezone), the lead owning each PR GitHub calls conflicting,
    or behind where the base must be merged in, is asked once per head to merge it: a PR another merge has just put in
    conflict is told within a poll. GitHub reports BEHIND only where that is required. A held PR, or one keeping its
    sandbox, is not asked: a merge and push would redeploy the sandbox under the owner's try-out; the ask comes when
    the hold ends."""
    if not is_working_time(now, config):
        return []
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        """
        SELECT * FROM review_prs WHERE closed_at IS NULL AND NOT draft AND merge_state IN (?, ?)
        AND held_at IS NULL AND NOT persist_sandbox
        AND (conflict_asked_oid IS NULL OR conflict_asked_oid != head_oid)
        """,
        (CONFLICTING, BEHIND),
    ).fetchall():
        owner = _find_owning_lead(conn, config, row)
        if owner is None:
            continue
        conn.execute(
            "UPDATE review_prs SET conflict_asked_oid = ?, conflict_asked_at = ? WHERE ref = ?",
            (row["head_oid"], now, row["ref"]),
        )
        base, head = row["base"], row["head"]
        what = f"has merge conflicts with {base}" if row["merge_state"] == CONFLICTING else f"is behind {base}"
        text = (
            f"{row['url']} ({row['title']}) {what}. Merge {base} into {head} and resolve it: a merge, never a rebase "
            "or force push; change no meaning without saying so on the PR; let CI run again. Then report the result "
            'in one line: bridge board "…" --type report.'
        )
        told.append(tell_owner(conn, owner, text, now))
    return told


def _find_owning_lead(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> Owner | None:
    """The lead above the owning session; the session itself when no lead is live."""
    owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
    if owner is None or owner.via == "lead":
        return owner
    display, surface = find_lead_of(conn, owner.surface)
    lead = map_lead_to_owner(conn, config, surface, display) if surface else None
    return lead or owner


def ask_to_mark_drafts_ready(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """A draft is not on the owner's table. The lead that owns it is asked once per draft spell to mark it ready on
    GitHub when it is."""
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        "SELECT * FROM review_prs WHERE closed_at IS NULL AND draft AND reviewed_at IS NULL AND draft_asked_at IS NULL"
    ).fetchall():
        if is_backport_base(config.backport_bases, str(row["base"])) or DO_NOT_MERGE_RE.search(str(row["title"])):
            continue
        owner = _find_owning_lead(conn, config, row)
        if owner is None:
            continue
        conn.execute("UPDATE review_prs SET draft_asked_at = ? WHERE ref = ?", (now, row["ref"]))
        text = (
            f"{row['url']} ({row['title']}) is a draft on GitHub, so it is not on {config.owner_name}'s review table. "
            f"When it is ready for review, mark it ready there: gh pr ready {row['number']} --repo {row['repo']}. If "
            'it is not ready yet, say why in one line: bridge board "…" --type report.'
        )
        told.append(tell_owner(conn, owner, text, now))
    return told


def ask_for_docs(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Once per large PR, of whoever owns it now; a PR with no owner is asked for when one appears."""
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        "SELECT * FROM review_prs WHERE closed_at IS NULL AND doc_file IS NULL AND doc_asked_at IS NULL"
    ).fetchall():
        if not is_worth_preparing(row, config, now):
            continue
        owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        conn.execute("UPDATE review_prs SET doc_asked_at = ? WHERE ref = ?", (now, row["ref"]))
        name = f"{row['repo']}#{row['number']}"
        text = (
            f"{row['url']} ({TITLE_SLOT}) is large, so {config.owner_name}'s review needs a document. Write a local "
            f"HTML file exactly as {REVIEW_DOC_SPEC} lays it out: essence visible, details folded; it opens with four "
            "labelled lines (For, Problem today, After, Size and risk; You decide only for a thing to check or to say "
            "that questions follow, asked in a last section, Questions for you) for a "
            "reader who never saw this code, then What else could break, Checks and a folded Where to look, plus "
            "How it works (a before and after diagram) and How to test (UI steps) where they apply; "
            "a concrete scenario per change, "
            "every internal name a click term; each reason marked observed, reproduced or from-code. It informs, it "
            "does not sell. "
            f"{read_overlay(config, 'doc-reviews', DOC_REVIEWS_RULE)} "
            f"Register it: guild review doc {name} /path/file.html. {DOC_HEAD_RULE} "
            f"Also give its {config.review_channel_name} description now, at most {DESCRIPTION_MAX_WORDS} words, "
            "what it does, not "
            f'its title: guild review sentence {name} "…"'
        )
        told.append(tell_owner(conn, owner, fit_title(text, str(row["title"])), now))
    return told


def ask_for_usage_sections(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Once per PR that says it only enables something and lacks How this will be used, of whoever owns it then; a PR
    with no owner is asked for when one appears. No reminder follows: the page keeps showing the gap."""
    told: list[tuple[int, Recipient]] = []
    for row in conn.execute(
        "SELECT * FROM review_prs WHERE closed_at IS NULL AND NOT draft AND usage_missing IS NOT NULL "
        "AND usage_asked_at IS NULL"
    ).fetchall():
        if is_backport_base(config.backport_bases, str(row["base"])):
            continue
        owner = find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]))
        if owner is None:
            continue
        conn.execute("UPDATE review_prs SET usage_asked_at = ? WHERE ref = ?", (now, row["ref"]))
        text = (
            f"{row['url']} ({TITLE_SLOT}) says it only enables something ('{row['usage_missing']}'), so it is not "
            f"ready for {config.owner_name} until its description has a section headed 'How this will be used', near "
            "the top, in plain sentences: (1) the problem in the product today; (2) where this PR sits in the plan, "
            "numbered steps linking the sibling PRs and issues, each marked built or not built; (3) what switches it "
            "on, where, and who decides; (4) what happens if it is never switched on; (5) the named risk of using it "
            "wrong (`bridge` skill, review-doc.md). If it does not only enable something, add a body line 'Not an "
            "enabling PR: <reason>' instead."
        )
        told.append(tell_owner(conn, owner, fit_title(text, str(row["title"])), now))
    return told


def map_events_to_outcome(stdout: str, channel_id: str, text: str) -> SendOutcome:
    """Only tool events count. Without the connector the model has been seen to invent a tool result in its text."""
    calls: dict[object, dict[str, Any]] = {}
    results: dict[object, dict[str, Any]] = {}
    for block in read_event_blocks(stdout):
        if block.get("type") == "tool_use" and block.get("name") == SEND_TOOL:
            calls[block.get("id")] = block
        elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
            results[block.get("tool_use_id")] = block
    if not calls:
        return SendOutcome(FAILED, None, f"{NEVER_CALLED}; nothing was posted")
    # A call with no answer may have gone through, so only an explicit error on every call means nothing was sent.
    sent_ids = [call_id for call_id in calls if not (results.get(call_id) or {}).get("is_error")]
    if not sent_ids:
        last = results[list(calls)[-1]]
        return SendOutcome(FAILED, None, f"the send tool returned an error: {str(last.get('content'))[:200]}")
    notes: list[str] = []
    if len(sent_ids) > 1:
        notes.append(f"the send tool went through {len(sent_ids)} times")
    if all(call_id not in results for call_id in sent_ids):
        notes.append(ANSWER_LOST)
    sent: Any = calls[sent_ids[0]].get("input") or {}
    if sent.get("channel_id") != channel_id or sent.get("message") != text:
        notes.append("the text or channel sent differs from what was asked")
    answers = " ".join(str((results.get(call_id) or {}).get("content")) for call_id in sent_ids)
    link = SLACK_MESSAGE_LINK.search(answers.replace("\\\\/", "/").replace("\\/", "/"))
    if link is None:
        return SendOutcome(POSTED_NO_LINK, None, "; ".join(notes) or LINK_UNKNOWN)
    return SendOutcome(POSTED, link.group(0), "; ".join(notes) or None)


def read_event_blocks(stdout: str) -> Iterator[dict[str, Any]]:
    for line in stdout.splitlines():
        try:
            event: Any = json.loads(line)
        except ValueError:
            continue
        message: Any = cast(dict[str, Any], event).get("message") if isinstance(event, dict) else None
        content: Any = cast(dict[str, Any], message).get("content") if isinstance(message, dict) else None
        for block in cast(list[Any], content) if isinstance(content, list) else []:
            if isinstance(block, dict):
                yield cast(dict[str, Any], block)


def build_send_command(tool: str, tool_input: dict[str, object]) -> list[str]:
    """The tool is not pre-allowed: in dontAsk mode only the send gate's "allow" lets it run, and the gate allows one
    call with exactly this input, whatever the text asks the model to do. No setting source is read, so the user's own
    hooks stay off while the gate's runs."""
    prompt = (
        f"Call {tool} exactly once with exactly this JSON as its input, changing nothing, then stop:\n"
        + json.dumps(tool_input, ensure_ascii=False)
    )
    gate = {"type": "command", "command": f"{shlex.quote(sys.executable)} -m bridge.send_gate"}
    settings = {"hooks": {"PreToolUse": [{"matcher": tool, "hooks": [gate]}]}}
    return [
        shutil.which(claude_command()) or claude_command(), "-p", prompt,
        "--model", REVIEW_POST_MODEL,
        "--setting-sources", "",
        "--settings", json.dumps(settings),
        "--tools", "",
        "--permission-mode", "dontAsk",
        "--max-turns", "2",
        "--no-session-persistence",
        "--output-format", "stream-json",
        "--verbose",
    ]  # fmt: skip


def build_send_env(approved: dict[str, str] | None = None) -> dict[str, str]:
    """launchd sets neither USER nor LOGNAME, and without them claude reads as logged out. claude -p starts its turn
    before the claude.ai connectors connect unless told to wait, and the model then only writes the call as text."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "AGTERM_"))}
    user = pwd.getpwuid(os.getuid()).pw_name
    return {**env, "USER": user, "LOGNAME": user, "MCP_CONNECTION_NONBLOCKING": "false", **(approved or {})}


def send_to_slack(
    config: Config, text: str, still_claimed: Callable[[], bool] = lambda: True, channel_id: str | None = None
) -> SendOutcome:
    """To the review channel unless a channel is named."""
    channel = config.review_channel_id if channel_id is None else channel_id
    if not channel:
        return SendOutcome(
            FAILED, None, "no channel to send to" if channel_id is not None else "review_channel_id is not set"
        )
    try:
        stdout = run_approved_call(SEND_TOOL, {"channel_id": channel, "message": text}, still_claimed)
    except OSError as exc:
        return SendOutcome(FAILED, None, f"claude did not start: {type(exc).__name__}")
    return map_events_to_outcome(stdout, channel, text)


def run_approved_call(
    tool: str, tool_input: dict[str, object], still_claimed: Callable[[], bool] = lambda: True
) -> str:
    """The events of a claude -p run that may make one call: this tool with exactly this input. A second run only if
    the first never called the tool: the connector can still be connecting at start, and such a run did nothing."""
    with tempfile.TemporaryDirectory(prefix="bridge-send-") as gate_dir:
        # One once-file for every run: the call goes through at most once.
        approved = {APPROVED_ENV: map_call_to_digest(tool, tool_input), ONCE_ENV: str(Path(gate_dir) / "sent")}
        env = build_send_env(approved)
        stdout = ""
        for attempt in range(SEND_ATTEMPTS):
            if attempt:
                time.sleep(CONNECTOR_RETRY_S)
                if not still_claimed():
                    return stdout
            try:
                done = subprocess.run(
                    build_send_command(tool, tool_input),
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=state_dir(),
                    stdin=subprocess.DEVNULL,
                    timeout=SEND_TIMEOUT_S,
                    check=False,
                )
                stdout = done.stdout
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or b"").decode("utf-8", "replace")
            blocks = read_event_blocks(stdout)
            if any(block.get("type") == "tool_use" and block.get("name") == tool for block in blocks):
                return stdout
        return stdout


def read_tool_answer(stdout: str, tool: str) -> tuple[str | None, str | None]:
    """(the tool's answer, None) or (None, why there is none). Only tool events count, as for a send, and as there,
    a call the gate refused may come before the one that went through: only an error on every call means it failed."""
    calls: list[object] = []
    results: dict[object, dict[str, Any]] = {}
    for block in read_event_blocks(stdout):
        if block.get("type") == "tool_use" and block.get("name") == tool:
            calls.append(block.get("id"))
        elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
            results[block.get("tool_use_id")] = block
    if not calls:
        return None, NEVER_CALLED
    answered = [results[call] for call in calls if call in results and not results[call].get("is_error")]
    if answered:
        return _map_result_to_text(answered[0]), None
    if any(call not in results for call in calls):
        return None, NO_ANSWER
    return None, f"the tool returned an error: {_map_result_to_text(results[calls[-1]])[:200]}"


def _map_result_to_text(result: dict[str, Any]) -> str:
    content: Any = result.get("content")
    parts = cast(list[Any], content) if isinstance(content, list) else [content]
    return "".join(
        str(cast(dict[str, Any], part).get("text", "")) if isinstance(part, dict) else str(part) for part in parts
    )


def run_review_post(conn: sqlite3.Connection, config: Config, ref: str, claim: int | None = None) -> SendOutcome | None:
    """The detached sender. It acts only on its own claim, and sends outside any transaction. A sender that was stopped
    and comes back after its claim expired finds a newer claim, or none, and does nothing."""
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ? AND post_state = ?", (ref, SENDING)).fetchone()
    if row is None or (claim is not None and row["post_started_at"] != claim):
        return None
    own_claim = row["post_started_at"]
    # Things can change between the claim and this start, by a poll of GitHub.
    step = map_row_to_post_step(conn, config, row)
    if step != SENDING:
        # Only its own claim: a post recorded by hand meanwhile must stay recorded.
        with transaction(conn):
            conn.execute(
                "UPDATE review_prs SET post_state = ? WHERE ref = ? AND post_state = ? AND post_started_at = ?",
                (step, ref, SENDING, own_claim),
            )
        return None
    text = map_pr_to_slack_text(
        str(row["url"]),
        str(row["sentence"]),
        bool(row["post_direct"]),
        json.loads(str(row["post_mentions"] or "[]")),
        str(row["post_comment"] or ""),
    )
    if config.review_post_dry_run:
        with (state_dir() / "review-posts.log").open("a") as log:
            log.write(
                json.dumps({"at": now_ms(), "ref": ref, "channel": config.review_channel_id, "text": text}) + "\n"
            )
        outcome = SendOutcome(DRY_RUN, None, None)
    else:

        def still_claimed() -> bool:
            current = conn.execute(
                "SELECT post_state, post_started_at FROM review_prs WHERE ref = ?", (ref,)
            ).fetchone()
            return current["post_state"] == SENDING and current["post_started_at"] == own_claim

        if not still_claimed():
            return None
        outcome = send_to_slack(config, text, still_claimed)
    with transaction(conn):
        conn.execute(
            """
            UPDATE review_prs SET post_state = ?, post_link = ?, post_detail = ?, post_at = ?
            WHERE ref = ? AND post_state = ? AND post_started_at = ?
            """,
            (outcome.state, outcome.link, outcome.detail, now_ms(), ref, SENDING, own_claim),
        )
        if outcome.state == POSTED and outcome.link:
            # The owner's own post: its question holds the merge now, not at the next channel read.
            from bridge.review_slack import record_sent_post

            record_sent_post(conn, config, text, outcome.link, now_ms())
    return outcome


def spawn_review_post(ref: str, claim: int) -> None:
    subprocess.Popen(
        [sys.executable, "-m", "bridge", "_review-post", ref, str(claim)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def map_arg_to_ref(conn: sqlite3.Connection, text: str) -> str:
    """A PR URL, repo#n, org/repo#n or a number that names one PR in the queue."""
    match = re.search(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", text) or re.fullmatch(
        r"(?:([\w./-]+)#)?#?(\d+)", text.strip()
    )
    if match is None:
        raise ReviewError(f"not a PR: {text}")
    repo, number = match.group(1), int(match.group(2))
    found = [
        r
        for r in conn.execute("SELECT ref, repo, closed_at FROM review_prs WHERE number = ?", (number,))
        if repo is None or str(r["repo"]) == repo or str(r["repo"]).endswith(f"/{repo}")
    ]
    # A bare number once landed on a closed PR in another repo; an open one wins, and two open ones need the repo.
    open_rows = [r for r in found if r["closed_at"] is None]
    rows = open_rows or found
    if len(rows) != 1:
        repos = ", ".join(sorted(str(r["repo"]) for r in rows))
        raise ReviewError(f"{text} names {len(rows)} PRs in the queue ({repos}); give it as owner/repo#{number}")
    return str(rows[0]["ref"])
