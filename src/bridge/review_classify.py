import itertools
import json
import re
import sqlite3
import time
from dataclasses import dataclass

from bridge.agent_prefix import CLAUDE_PREFIX
from bridge.config import Config
from bridge.review_github import (
    FetchedComment,
    Said,
    list_unanswered_colleague_comments,
    map_iso_to_ms,
)

WAKES_PER_HOUR_MAX = 3
HOUR_MS = 3_600_000
CLOCK_SKEW_MS = 60_000
SETTLE_MS = 30_000
COMMENTS_LIST_LAG_MS = 60_000
"""GitHub's comment lists can lag the PR's updatedAt that a new comment set: a read this soon after a change is made
again next round."""
UNCLASSIFIED_LOG_AFTER_MS = 3 * 60_000
"""Past its settle a comment gets its verdict within a scan (30 s) and a poll round (90 s); past this, each round logs
that it still waits."""
OPAQUE_MARK_WINDOW_MS = 600_000
VISIBLE_MARK_WINDOW_MS = 90_000
REMOTE_ACTIVE_WINDOW_MS = 900_000
MARKS_KEPT_MS = 7 * 24 * 3_600_000
BRANCH_WRITES_KEPT_MS = 30 * 24 * 3_600_000
WAITING_COMMAND_WINDOW_MS = 2 * HOUR_MS
MARK_COMMAND_CHARS = 16_000
BODY_PREFIX_CHARS = 60


HIS = "his"
AGENT = "agent"
UNCLEAR = "unclear"
OLD = "old"
COLLEAGUE = "colleague"
REVIEWER = "reviewer"
_WAKING = (HIS, COLLEAGUE, REVIEWER)
APPROVED = "APPROVED"
CHANGES_REQUESTED = "CHANGES_REQUESTED"
AGENT_PREFIX = CLAUDE_PREFIX


_REPO_PATH_RE = re.compile(r"repos/([\w.-]+/[\w.-]+)/(?:pulls|issues)/(\d+)/")
_REPO_ONLY_RE = re.compile(r"repos/([\w.-]+/[\w.-]+)/")
_PR_CMD_RE = re.compile(
    r"\bgh\s+pr\s+(?:comment|review)\b(?:\s+(-\S+\s+\S+\s+)*(?:(\d+)|\S*github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)))?"
)
_API_WRITE_RE = re.compile(r"\bgh\s+api\b[^\n;|&]*?(?:/comments|/replies|/reviews)\b[^\n;|&]*")
_API_WRITE_FLAG_RE = re.compile(r"(?:-X\s*POST|--method\s+POST|\s-[fF]\s|--field|--raw-field|--input)")
_API_NOT_CREATE_RE = re.compile(r"(?:-X\s*|--method[\s=]+)(?:PATCH|PUT|DELETE|GET)\b", re.I)
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_SHELL_RUNS_NEXT_RE = re.compile(r"(?:\s-[a-z]*c|\beval)\s+$")
_GRAPHQL_WRITE_RE = re.compile(
    r"\bgh\s+api\b[^\n;|&]*?\bgraphql\b.*\b(?:addPullRequestReview\w*|addComment|submitPullRequestReview)\b", re.S
)
_GIT_WRITE_RE = re.compile(r"\bgit((?:\s+-[Cc]\s+\S+)*)\s+(commit|push)\b([^\n;&|]*)")
_REDIRECT_RE = re.compile(r"\d*[<>]")
_WAITING_COMMAND_RE = re.compile(r"--watch\b|\bsleep\b|\buntil\b|\bwhile\b|\bwait\b")
_OPAQUE_BODY_RE = re.compile(
    r"--body-file|-F\s+\S*=@|body=@|--input|-[fF]\s+body=[\"']?\$|--body\s+[\"']?\$[^(]|-b\s+[\"']?\$[^(]"
)


@dataclass(frozen=True)
class Mark:
    at: int
    command: str


def store_comments(
    conn: sqlite3.Connection, config: Config, ref: str, updated_at: str, comments: list[FetchedComment], now: int
) -> None:
    """The PR counts as read for updated_at only once that change is COMMENTS_LIST_LAG_MS old; nothing reads it again
    until it changes. A comment that a read counted for a change at or after it did not return is logged when a later
    read stores it."""
    read = conn.execute("SELECT comments_read_for FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    read_for = map_iso_to_ms(read[0]) if read else None
    known = {str(r[0]) for r in conn.execute("SELECT comment_id FROM review_comments WHERE ref = ?", (ref,))}
    for comment in comments:
        if is_worth_keeping(config, comment):
            # An inline comment carries when it was drafted, so one in a review submitted later is not late.
            if (
                read_for is not None
                and comment.review_id is None
                and comment.comment_id not in known
                and comment.created_at <= read_for
            ):
                print(
                    f"review comments of {ref}: {comment.comment_id} of {_format_utc(comment.created_at)} was not in "
                    f"the read for the PR's change at {_format_utc(read_for)}; stored only now, by the read for "
                    f"{updated_at}",
                    flush=True,
                )
            conn.execute(
                """
                INSERT INTO review_comments (ref, comment_id, created_at, body, url, parent_id, parent_author, author,
                                             state, commit_id, review_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ref, comment_id) DO UPDATE SET
                    author = coalesce(author, excluded.author), review_id = coalesce(review_id, excluded.review_id)
                """,
                (ref, comment.comment_id, comment.created_at, comment.body, comment.url, comment.parent_id,
                 comment.parent_author, comment.author, comment.state, comment.commit_id, comment.review_id),
            )  # fmt: skip
    changed_at = map_iso_to_ms(updated_at)
    settled = changed_at is None or now - changed_at >= COMMENTS_LIST_LAG_MS
    conn.execute(
        """
        UPDATE review_prs SET comments_read_for = coalesce(?, comments_read_for), colleague_comments = ?
        WHERE ref = ?
        """,
        (updated_at if settled else None, json.dumps(map_ref_to_colleague_waits(conn, config, ref)), ref),
    )


def map_ref_to_colleague_waits(conn: sqlite3.Connection, config: Config, ref: str) -> tuple[str, ...]:
    rows = conn.execute(
        """
        SELECT author, created_at, body, state FROM review_comments
        WHERE ref = ? AND author IS NOT NULL AND (comment_id LIKE 'i%' OR comment_id LIKE 'r%')
        """,
        (ref,),
    ).fetchall()
    said = [Said(str(r["author"]), int(r["created_at"]), str(r["body"]), r["state"]) for r in rows]
    return list_unanswered_colleague_comments(said, config.review_author, config.review_bot_logins)


def is_worth_keeping(config: Config, comment: FetchedComment) -> bool:
    """The owner's account's words and reviews; the review bot's comments and change requests, not its approvals; a
    person's words and verdicts. Apps such as CI are nobody's review."""
    if not comment.author or comment.state in ("DISMISSED", "PENDING"):
        return False
    if is_his_account(config, comment.author):
        return True
    # Theirs with no text and no verdict only wraps inline comments, which are read one by one.
    if comment.state == "COMMENTED" and not comment.body.strip():
        return False
    if is_review_bot(config, comment.author):
        return comment.state != APPROVED
    return not comment.by_app


def is_his_account(config: Config, login: str) -> bool:
    return login.casefold() == config.review_author.casefold()


def is_review_bot(config: Config, login: str) -> bool:
    return login.casefold() in {bot.casefold() for bot in config.review_bot_logins}


def map_command_to_comment_targets(command: str) -> list[tuple[str | None, int | None]]:
    """(repo, number) of each PR a shell command comments on under the account; None means it cannot be read."""
    command = command.replace("\\\n", " ")
    targets: list[tuple[str | None, int | None]] = []
    for match in _PR_CMD_RE.finditer(command):
        number = match.group(2) or match.group(4)
        targets.append((match.group(3), int(number) if number else None))
    for match in _API_WRITE_RE.finditer(command):
        text = match.group(0)
        # Editing or deleting a comment posts no new one.
        if not _API_WRITE_FLAG_RE.search(text) or _API_NOT_CREATE_RE.search(_convert_command_to_shell_words(text)):
            continue
        path = _REPO_PATH_RE.search(text)
        repo_only = _REPO_ONLY_RE.search(text)
        targets.append(
            (path.group(1), int(path.group(2))) if path else (repo_only.group(1) if repo_only else None, None)
        )
    if _GRAPHQL_WRITE_RE.search(command):
        targets.append((None, None))
    return list(dict.fromkeys(targets))


def record_agent_marks(conn: sqlite3.Connection, conversation_id: str, commands: list[tuple[str, int]]) -> None:
    for command, at in commands:
        for repo, number in map_command_to_comment_targets(command):
            conn.execute(
                "INSERT INTO review_agent_marks (at, conversation_id, repo, number, command) VALUES (?, ?, ?, ?, ?)",
                (at, conversation_id, repo, number, command[:MARK_COMMAND_CHARS]),
            )


def map_command_to_branch_writes(command: str) -> list[str | None]:
    """Branches a shell command commits or pushes to; None is the session's own branch. Every commit carries the
    same GitHub account, so a session's own git commands are what tells who wrote to a branch."""
    branches: list[str | None] = []
    for match in _GIT_WRITE_RE.finditer(command.replace("\\\n", " ")):
        args = list(itertools.takewhile(lambda arg: not _REDIRECT_RE.match(arg), match.group(3).split()))
        if "--dry-run" in args or ("-n" in args and match.group(2) == "push"):
            continue
        positional = [arg for arg in args if not arg.startswith("-")]
        if match.group(2) == "push" and len(positional) >= 2:
            target = positional[-1].split(":")[-1].removeprefix("+").removeprefix("refs/heads/")
            branches.append(None if target in ("", "HEAD") else target)
        else:
            branches.append(None)
    return branches


def record_branch_writes(conn: sqlite3.Connection, conversation_id: str, commands: list[tuple[str, int]]) -> None:
    row = conn.execute(
        "SELECT branch FROM instances WHERE conversation_id = ? ORDER BY last_observed_at DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    own = row["branch"] if row else None
    for command, at in commands:
        for branch in map_command_to_branch_writes(command):
            if branch or own:
                conn.execute(
                    """
                    INSERT INTO review_branch_writes (conversation_id, branch, at) VALUES (?, ?, ?)
                    ON CONFLICT (conversation_id, branch, repo) DO UPDATE SET at = max(at, excluded.at)
                    """,
                    (conversation_id, branch or own, at),
                )


def record_host_pushes(
    conn: sqlite3.Connection, config: Config, conversation_id: str, pushes: list[tuple[str, str]], at: int
) -> None:
    """A host worker's transcript stays on its host: the push the guard passed is what tells bridge it wrote there,
    and to which repo, which is often not the one its checkout holds."""
    for repo, branch in pushes:
        conn.execute(
            """
            INSERT INTO review_branch_writes (conversation_id, branch, at, repo) VALUES (?, ?, ?, ?)
            ON CONFLICT (conversation_id, branch, repo) DO UPDATE SET at = max(at, excluded.at)
            """,
            (conversation_id, branch, at, repo),
        )


def load_marks(conn: sqlite3.Connection, repo: str, number: int) -> list[Mark]:
    rows = conn.execute(
        """
        SELECT at, command FROM review_agent_marks
        WHERE (repo IS NULL OR lower(repo) = lower(?)) AND (number IS NULL OR number = ?)
        """,
        (repo, number),
    ).fetchall()
    return [Mark(int(r["at"]), str(r["command"])) for r in rows]


def _convert_command_to_shell_words(command: str) -> str:
    """Drops quoted prose, such as a comment's body, and keeps a quoted word or a script handed to bash -c or eval."""

    def keep(match: re.Match[str]) -> str:
        inner = match.group(0)[1:-1]
        if re.fullmatch(r"[\w.-]*", inner) or _SHELL_RUNS_NEXT_RE.search(command[: match.start()]):
            return inner
        return "''"

    return _QUOTED_RE.sub(keep, command)


def _convert_text_to_comparable(text: str) -> str:
    return "".join(ch for ch in text if ch not in "\\\"'`" and not ch.isspace())


def classify_comment(
    created_at: int,
    body: str,
    parent_id: str | None,
    parent_author: str | None,
    parent_verdict: str | None,
    author: str,
    marks: list[Mark],
    remote_active: str | None,
    prefix_from_ms: int = 0,
) -> tuple[str, str | None]:
    """Whose words these are, under an account the agents share. Agents start what they post with the prefix, and the
    owner never does, so since that rule the prefix decides. Before it, the sessions' commands were the only clue, and
    every doubt landed short of a wake: a false "owner's" would wake a worker for its own reply."""
    if body.lstrip().startswith(AGENT_PREFIX):
        return AGENT, f"it starts with {AGENT_PREFIX}"
    if created_at >= prefix_from_ms:
        return HIS, None
    wanted = _convert_text_to_comparable(body)[:BODY_PREFIX_CHARS]
    near_visible = False
    for mark in marks:
        age = created_at - mark.at
        if age < -CLOCK_SKEW_MS:
            continue
        # A mark dates when the command began, and it may have waited on CI before posting.
        if wanted and wanted in _convert_text_to_comparable(mark.command):
            return AGENT, "a session's command posted this text"
        if age <= OPAQUE_MARK_WINDOW_MS and _OPAQUE_BODY_RE.search(mark.command):
            return AGENT, "a session posted a comment here at that time"
        # Only the shell can wait: "until" inside a comment's text is prose.
        waited = age <= WAITING_COMMAND_WINDOW_MS and _WAITING_COMMAND_RE.search(
            _convert_command_to_shell_words(mark.command)
        )
        if age <= VISIBLE_MARK_WINDOW_MS or waited:
            near_visible = True
    if near_visible:
        return UNCLEAR, "a session posted a comment here at that time"
    if parent_id is not None and (parent_author != author or parent_verdict != HIS):
        return UNCLEAR, "a reply on a thread the owner did not start; agents answer those under the owner's account"
    if remote_active:
        return UNCLEAR, f"a {remote_active} session was active on this PR; bridge cannot see its commands"
    return HIS, None


def find_remote_active(conn: sqlite3.Connection, ref: str, head: str, at: int) -> str | None:
    """The host of a remote session active on the PR around that time."""
    for row in conn.execute(
        """
        SELECT s.host, s.data, s.activity_at, EXISTS (
            SELECT 1 FROM remote_refs r WHERE r.host = s.host AND r.key = s.key AND r.ref = ?) AS on_ref
        FROM remote_sessions s
        """,
        (ref,),
    ):
        activity = row["activity_at"]
        if activity is None or abs(at - int(activity)) > REMOTE_ACTIVE_WINDOW_MS:
            continue
        if row["on_ref"] or f'"branch": {json.dumps(head)}' in str(row["data"]):
            return str(row["host"])
    return None


def classify_pending_comments(conn: sqlite3.Connection, config: Config, scanned_from: int) -> None:
    """A comment waits until a transcript scan that began after it has run, or its session's mark could still be
    unread. Without any scan there is no verdict and no wake."""
    rows = conn.execute(
        """
        SELECT c.ref, c.comment_id, c.created_at, c.body, c.parent_id, c.parent_author, c.author, c.state,
               c.commit_id, c.quiet, p.repo, p.number, p.head, p.first_seen_at, p.others_from, p.approved_by
        FROM review_comments c JOIN review_prs p ON p.ref = c.ref
        WHERE c.verdict IS NULL AND c.created_at + ? < ?
        ORDER BY c.created_at
        """,
        (SETTLE_MS, scanned_from),
    ).fetchall()
    for row in rows:
        ref = str(row["ref"])
        created_at = int(row["created_at"])
        if row["author"] is not None and not is_his_account(config, str(row["author"])):
            verdict, reason = classify_others_comment(conn, config, row)
        elif created_at < int(row["first_seen_at"]):
            verdict, reason = OLD, None
        elif row["state"] is not None and not str(row["body"]).strip():
            found = classify_review_by_its_comments(conn, ref, str(row["comment_id"]))
            if found is None:
                continue
            verdict, reason = found
        else:
            parent = conn.execute(
                "SELECT verdict FROM review_comments WHERE ref = ? AND comment_id = ?", (ref, row["parent_id"])
            ).fetchone()
            verdict, reason = classify_comment(
                created_at,
                str(row["body"]),
                row["parent_id"],
                row["parent_author"],
                parent["verdict"] if parent else None,
                config.review_author,
                load_marks(conn, str(row["repo"]), int(row["number"])),
                find_remote_active(conn, ref, str(row["head"]), created_at),
                config.agent_prefix_from_ms,
            )
        # Reread once after the marking fix: what turns out the owner's is older than the fix, and an agent answered it.
        told_at = created_at if row["quiet"] and verdict in _WAKING else None
        owner_asked_at = created_at if row["quiet"] and verdict == UNCLEAR else None
        conn.execute(
            """
            UPDATE review_comments SET verdict = ?, reason = ?, told_at = ?, owner_asked_at = ?
            WHERE ref = ? AND comment_id = ?
            """,
            (verdict, reason, told_at, owner_asked_at, ref, row["comment_id"]),
        )
    record_owner_reviews(conn, config)


def log_unclassified_comments(conn: sqlite3.Connection, now: int, scanned_from: int | None) -> None:
    row = conn.execute(
        """
        SELECT count(*) AS waiting, c.ref, c.comment_id, min(c.created_at) AS oldest
        FROM review_comments c JOIN review_prs p ON p.ref = c.ref
        WHERE c.verdict IS NULL AND p.closed_at IS NULL AND c.created_at + ? <= ?
        """,
        (SETTLE_MS + UNCLASSIFIED_LOG_AFTER_MS, now),
    ).fetchone()
    if not row["waiting"]:
        return
    scan = (
        "no transcript scan has finished since serve started"
        if scanned_from is None
        else f"this round classified against the scan begun at {_format_utc(scanned_from)}"
    )
    print(
        f"review poll: {row['waiting']} comment(s) have no verdict past their settle; the oldest, {row['comment_id']} "
        f"of {row['ref']}, for {(now - int(row['oldest']) - SETTLE_MS) // 60_000} min; {scan}",
        flush=True,
    )


def _format_utc(at: int) -> str:
    return time.strftime("%m-%d %H:%M:%S UTC", time.gmtime(at / 1000))


def record_owner_reviews(conn: sqlite3.Connection, config: Config) -> None:
    """His own words on GitHub are his review, as much as one sent from the page: when his latest came. Read from all
    his comments each time, so those classified before bridge kept this count too."""
    conn.execute(
        """
        UPDATE review_prs SET owner_reviewed_by = ?, owner_reviewed_at = (
            SELECT max(created_at) FROM review_comments c WHERE c.ref = review_prs.ref AND c.verdict = ?)
        WHERE closed_at IS NULL AND ref IN (SELECT ref FROM review_comments WHERE verdict = ?)
        """,
        (config.review_author, HIS, HIS),
    )


def classify_review_by_its_comments(
    conn: sqlite3.Connection, ref: str, review_id: str
) -> tuple[str, str | None] | None:
    """A review with no text of its own is whoever wrote its inline comments; a reply on GitHub makes one too. None
    while any of them waits for a verdict."""
    verdicts = [
        r[0]
        for r in conn.execute("SELECT verdict FROM review_comments WHERE ref = ? AND review_id = ?", (ref, review_id))
    ]
    if not verdicts:
        return OLD, "a review with no text and no comments"
    if None in verdicts:
        return None
    if HIS in verdicts:
        return HIS, None
    if all(v in (AGENT, OLD) for v in verdicts):
        return AGENT, "its comments are an agent's"
    return UNCLEAR, "its comments are unclear"


def classify_others_comment(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> tuple[str, str | None]:
    """A colleague's or the review bot's. Only what came after bridge began reading them wakes anyone, except a
    colleague's standing APPROVED verdict: an approved PR waits on its owner however old that verdict is."""
    author = str(row["author"])
    standing = row["state"] == APPROVED and author in json.loads(str(row["approved_by"] or "[]"))
    read_from = max(int(row["first_seen_at"]), int(row["others_from"] or 0))
    if int(row["created_at"]) < read_from and not standing:
        return OLD, None
    if row["state"] in (APPROVED, CHANGES_REQUESTED):
        told = conn.execute(
            """
            SELECT 1 FROM review_comments WHERE ref = ? AND author = ? AND state = ? AND commit_id IS ?
            AND comment_id != ? AND verdict IN (?, ?)
            """,
            (row["ref"], author, row["state"], row["commit_id"], row["comment_id"], COLLEAGUE, REVIEWER),
        ).fetchone()
        if told:
            return OLD, "the same verdict on the same head already woke the owner"
    return (REVIEWER if is_review_bot(config, author) else COLLEAGUE), None


def prune_marks(conn: sqlite3.Connection, now: int) -> None:
    conn.execute("DELETE FROM review_agent_marks WHERE at < ?", (now - MARKS_KEPT_MS,))
    conn.execute("DELETE FROM review_branch_writes WHERE at < ?", (now - BRANCH_WRITES_KEPT_MS,))
