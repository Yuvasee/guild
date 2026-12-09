import itertools
import json
import os
import re
import sqlite3
import statistics
import threading
import traceback
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from bridge import review_github
from bridge.agent_typing import map_text_to_hash
from bridge.board import USER_CONVERSATION
from bridge.config import Config, claude_projects_dir
from bridge.errlog import log_error
from bridge.feed import ANSWER_KINDS, OPEN_KINDS
from bridge.gh_quota import CoreQuota, find_quota_refusal, read_quota
from bridge.guildview import map_body_to_sections, map_sections_to_card
from bridge.leads import find_lead_of, find_lead_on_surface, is_conversation_locked, list_leads, list_tab_lineage
from bridge.review_classify import HIS
from bridge.review_github import (
    GitHubError,
    RoundOver,
    bound_gh_round,
    list_loc_excluded,
    map_files_to_loc,
    map_iso_to_ms,
)
from bridge.transcript import map_message_to_text

PR_CACHE_FILE = "owner-stats-prs.json"
PR_REFRESH_MS = 3_600_000
REFRESH_BUDGET_S = 300
"""A GitHub read's whole time: past it the read stops, keeps the cache and says why."""
FIRST_WAIT_S = 5
"""How long a page with no cached PRs waits for the first read before it shows the rest."""
SEARCH_CAP = 1000
WINDOW_DAYS = 30
READ_CHUNK = 4 << 20
MAX_RECORD = 64 << 20
"""A transcript line longer than this is skipped unread, so one runaway record cannot fill memory."""
OTHER = "other tabs"
AGENT_TYPED_WINDOW_MS = 30 * 60_000
"""How long after agent typing its prompt may come: a prompt typed into a busy tab waits for the turn to end."""
AGENT_TYPED_SKEW_MS = 60_000
"""How long before its record the prompt may come: the record is written once the command or delivery ended."""
FREEZE_DAY_AFTER_MS = 3_600_000
"""How long after a day ends its Messages values are kept for good: an agent's typing record lands up to a minute
after its prompt."""
TRANSCRIPT_KEEP_DAYS = 180
"""Claude Code's cleanupPeriodDays here: older transcripts are deleted, so their days have no Messages count."""
# Text bridge or Claude Code types into a tab: mail (and its older form), worker briefs, a lead's wake-up, another
# session's message, an Esc note.
_NOT_OWNER_PREFIXES = (
    "[bridge]", "You have bridge messages", "Your brief is in ", "Guild: you are ", "Caveat:", "[Request interrupted",
    "Another Claude session sent a message",
)  # fmt: skip
_PASTE_RE = re.compile(r"<pasted_content[^>]*>\s*")
_HARNESS_TAG_RE = re.compile(
    r"<(?:task-notification|system-reminder|local-command-[\w-]+|command-[\w-]+|bash-[\w-]+|user-prompt-submit-hook)\b"
)
_SLASH_COMMAND_RE = re.compile(r"/[A-Za-z][\w:-]*(?:\s|$)")
_PRS_QUERY = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    issueCount pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number repository { nameWithOwner } createdAt mergedAt closedAt additions deletions
      files(first: 100) { pageInfo { hasNextPage } nodes { path additions deletions } }
    } }
  }
}
"""
_PAGES_MAX = 25


@dataclass(frozen=True)
class OwnerPr:
    created_at: int
    merged_at: int | None
    closed_at: int | None
    loc: int


@dataclass
class PrCache:
    prs: dict[str, OwnerPr] = field(default_factory=lambda: {})
    fetched_at: int | None = None
    tried_at: int | None = None
    since_ms: int | None = None
    """The start of the last complete full read; None until one finished uncapped."""
    identity: list[str] = field(default_factory=lambda: [])
    """The account and LOC exclusions the PRs were read with: another pair means a full read anew."""
    error: str | None = None
    incomplete: str | None = None
    write_error: str | None = None
    loading: bool = False


def convert_ms_to_day(at: int, zone: ZoneInfo | None) -> str:
    return datetime.fromtimestamp(at / 1000, zone).strftime("%Y-%m-%d")


def count_per_day(stamps: Iterable[int], zone: ZoneInfo | None) -> Counter[str]:
    return Counter(convert_ms_to_day(at, zone) for at in stamps)


def is_owner_prompt(entry: dict[str, object], text: str) -> bool:
    """What the owner typed into a tab: not a headless `claude -p` run, a tool result, the harness's own entries or
    tags, a slash command, or text bridge typed for him; a paste counts, unless it is bridge's long mail, which lands
    as one."""
    if entry.get("isMeta") or entry.get("isSidechain") or entry.get("isCompactSummary"):
        return False
    if entry.get("promptSource") not in (None, "typed") or entry.get("entrypoint") == "sdk-cli":
        return False
    stripped = text.lstrip()
    paste = _PASTE_RE.match(stripped)
    if paste:
        stripped = stripped[paste.end() :]
    elif _HARNESS_TAG_RE.match(stripped):
        return False
    return not (stripped.startswith(_NOT_OWNER_PREFIXES) or _SLASH_COMMAND_RE.match(stripped))


Prompt = tuple[str, int, str | None]
"""A prompt's entry uuid, epoch ms and text hash."""


def list_owner_prompts(lines: Iterable[bytes]) -> list[Prompt]:
    """Each prompt the owner typed; a resumed transcript repeats earlier entries with the same uuid, so callers dedupe
    by it."""
    found: list[Prompt] = []
    for line in lines:
        # Most of a transcript is tool output: skip it unparsed.
        if b'"toolUseResult"' in line or not (b'"type":"user"' in line or b'"type": "user"' in line):
            continue
        try:
            entry: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        data = cast(dict[str, object], entry)
        if data.get("type") != "user":
            continue
        text = map_message_to_text(data.get("message"))
        at = map_iso_to_ms(str(data.get("timestamp") or "").replace("Z", "+00:00"))
        if text and at is not None and is_owner_prompt(data, text):
            found.append((str(data.get("uuid") or f"{at}:{text[:80]}"), at, map_text_to_hash(text)))
    return found


class PromptReader:
    """Transcripts only grow: each read parses the bytes added since the last one, so the page stays quick after
    its first load, and reads in bounded blocks, a half-written last line left for the next read. A line over
    MAX_RECORD is skipped and counted in `skipped`, whether it arrived whole or in parts."""

    def __init__(self) -> None:
        self._seen: dict[Path, tuple[int, bool, list[Prompt]]] = {}
        """Per file: the offset read to, whether it stopped inside a skipped line, the prompts so far."""
        self._lock = threading.Lock()
        self.skipped = 0

    def read(self, path: Path) -> list[Prompt]:
        with self._lock:
            offset, dropping, prompts = self._seen.get(path, (0, False, []))
            try:
                if path.stat().st_size < offset:
                    offset, dropping, prompts = 0, False, []
                prompts = list(prompts)
                with path.open("rb") as f:
                    f.seek(offset)
                    pending = bytearray()
                    while block := f.read(READ_CHUNK):
                        if dropping:
                            end = block.find(b"\n")
                            offset += len(block) if end < 0 else end + 1
                            if end < 0:
                                continue
                            block, dropping = block[end + 1 :], False
                        pending += block
                        cut = pending.rfind(b"\n") + 1
                        if cut:
                            lines = bytes(pending[:cut]).splitlines()
                            kept = [line for line in lines if len(line) <= MAX_RECORD]
                            self.skipped += len(lines) - len(kept)
                            prompts += list_owner_prompts(kept)
                            offset += cut
                            del pending[:cut]
                        if len(pending) > MAX_RECORD:
                            offset += len(pending)
                            pending.clear()
                            dropping = True
                            self.skipped += 1
            except OSError:
                return self._seen.get(path, (0, False, []))[2]
            self._seen[path] = (offset, dropping, prompts)
            return prompts


def map_conversations_to_agents(
    conn: sqlite3.Connection, config: Config, conversation_ids: Iterable[str]
) -> dict[str, str]:
    """The agent the owner spoke to in each conversation: the assistant, a lead (a worker counts under its lead), or
    OTHER; a locked tab's conversation is left out."""
    leads = {lead.name for lead in list_leads(conn)}
    named = leads | {config.assistant_handle}
    closed = {
        str(r[0]): str(r[1] or r[2])
        for r in conn.execute("SELECT conversation_id, parent_lead, parent_handle FROM closed_workers")
    }
    agents: dict[str, str] = {}
    for conversation_id in conversation_ids:
        if is_conversation_locked(conn, config, conversation_id):
            continue
        parent = closed.get(conversation_id)
        if parent in named:
            agents[conversation_id] = str(parent)
            continue
        row = conn.execute(
            "SELECT i.surface FROM conversations c JOIN instances i ON i.instance_id = c.instance_id "
            "WHERE c.conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        surface = row[0] if row else None
        lead = find_lead_on_surface(conn, find_lead_of(conn, surface)[1])
        if lead is not None:
            agents[conversation_id] = lead.name
            continue
        tabs = list_tab_lineage(conn, surface)
        marks = ",".join("?" * len(tabs))
        under_assistant = conn.execute(
            f"SELECT 1 FROM surfaces WHERE handle = ? AND (surface = ? OR agterm_session IN ({marks}))",
            (config.assistant_handle, surface, *tabs),
        ).fetchone()
        agents[conversation_id] = config.assistant_handle if under_assistant else OTHER
    return agents


def find_transcripts(conn: sqlite3.Connection, since: int) -> dict[str, Path]:
    known: dict[str, Path] = {}
    try:
        index = {path.stem: path for path in claude_projects_dir().glob("*/*.jsonl")}
    except OSError:
        index = {}
    for row in conn.execute(
        "SELECT conversation_id, transcript_path FROM conversations WHERE last_seen_at >= ?", (since,)
    ):
        stored = row[1]
        path = Path(stored) if stored and os.path.isfile(stored) else index.get(str(row[0]))
        if path is not None:
            known[str(row[0])] = path
    return known


class AgentTyping:
    """Text agents and bridge typed into a conversation's tab, by (conversation, text hash). Each record leaves out
    one prompt of that conversation with that text, typed from AGENT_TYPED_SKEW_MS before it (the record is written
    once the typing ran) to AGENT_TYPED_WINDOW_MS after it."""

    def __init__(self, conn: sqlite3.Connection, since: int) -> None:
        self.typed: dict[tuple[str, str], list[int]] = {}
        for conversation_id, text_hash, at in conn.execute(
            "SELECT conversation_id, text_hash, typed_at FROM agent_typing WHERE typed_at >= ? ORDER BY typed_at",
            (since - AGENT_TYPED_WINDOW_MS,),
        ):
            self.typed.setdefault((str(conversation_id), str(text_hash)), []).append(int(at))
        first = conn.execute("SELECT min(typed_at) FROM agent_typing").fetchone()
        self.first_at: int | None = int(first[0]) if first and first[0] is not None else None
        self.left_out = 0

    def take(self, conversations: Iterable[str], text_hash: str, at: int) -> bool:
        """Whether an agent typed this prompt into one of the conversations whose transcript holds it; the record that
        matches it matches no other."""
        for conversation_id in conversations:
            stamps = self.typed.get((conversation_id, text_hash), [])
            for n, typed_at in enumerate(stamps):
                if typed_at - AGENT_TYPED_SKEW_MS <= at <= typed_at + AGENT_TYPED_WINDOW_MS:
                    del stamps[n]
                    self.left_out += 1
                    return True
        return False


def count_tab_prompts(
    transcripts: dict[str, Path],
    agents: dict[str, str],
    read: Callable[[Path], list[Prompt]],
    typing: AgentTyping,
    since: int,
    zone: ZoneInfo | None,
) -> dict[str, Counter[str]]:
    """A prompt counts for the agent of the first transcript that holds it, and is matched against typing into any
    conversation whose transcript holds it, oldest prompt first: the result does not depend on the order read."""
    found: dict[str, tuple[int, str | None, str, list[str]]] = {}
    for conversation_id, path in transcripts.items():
        agent = agents.get(conversation_id)
        if agent is None:
            continue
        for key, at, text_hash in read(path):
            if at < since:
                continue
            if key in found:
                found[key][3].append(conversation_id)
            else:
                found[key] = (at, text_hash, agent, [conversation_id])
    per_agent: dict[str, Counter[str]] = {}
    for at, text_hash, agent, conversations in sorted(found.values(), key=lambda prompt: prompt[0]):
        if text_hash is not None and typing.take(conversations, text_hash, at):
            continue
        per_agent.setdefault(agent, Counter())[convert_ms_to_day(at, zone)] += 1
    return per_agent


def count_dashboard_messages(
    conn: sqlite3.Connection, config: Config, agents: dict[str, str], since: int, zone: ZoneInfo | None
) -> tuple[dict[str, Counter[str]], Counter[str]]:
    """The owner's dashboard messages, once under each agent they went to, and once in all; an answer to a post is a
    question answered, not a message. A locked tab's recipient counts nowhere."""
    named = {lead.name for lead in list_leads(conn)} | {config.assistant_handle}
    rows = conn.execute(
        """
        SELECT DISTINCT m.id, m.created_at, r.conversation_id, r.handle FROM messages m
        JOIN message_recipients r ON r.message_id = m.id
        WHERE m.from_conversation = ? AND m.created_at >= ?
          AND m.id NOT IN (SELECT answer_message_id FROM user_items WHERE answer_message_id IS NOT NULL)
        """,
        (USER_CONVERSATION, since),
    )
    pairs: set[tuple[int, str, int]] = set()
    for message_id, at, conversation_id, handle in rows:
        agent = agents.get(str(conversation_id))
        if agent is None:
            if is_conversation_locked(conn, config, str(conversation_id)):
                continue
            agent = str(handle) if handle in named else OTHER
        pairs.add((int(message_id), agent, int(at)))
    per_agent: dict[str, Counter[str]] = {}
    for _, agent, at in pairs:
        per_agent.setdefault(agent, Counter())[convert_ms_to_day(at, zone)] += 1
    total = count_per_day((at for _, at in {(message_id, at) for message_id, _, at in pairs}), zone)
    return per_agent, total


def find_unlocked(conn: sqlite3.Connection, config: Config) -> Callable[[object], bool]:
    """Whether a post's conversation is not a locked tab's, memoized: a feed has many posts from few tabs."""
    seen: dict[str, bool] = {}

    def is_unlocked(conversation_id: object) -> bool:
        if conversation_id is None:
            return True
        key = str(conversation_id)
        if key not in seen:
            seen[key] = not is_conversation_locked(conn, config, key)
        return seen[key]

    return is_unlocked


def count_answers(
    conn: sqlite3.Connection, config: Config, since: int, zone: ZoneInfo | None
) -> dict[str, Counter[str]]:
    """button: an option picked; pick: of those, the one the post recommended; typed: his own words; chat: the
    assistant relayed what he said in chat."""
    kinds = sorted(OPEN_KINDS)
    rows = conn.execute(
        f"""
        SELECT answered_at, answer, answered_by, options, body, from_conversation FROM user_items
        WHERE kind IN ({",".join("?" * len(kinds))}) AND answer IS NOT NULL AND answered_at >= ?
        """,
        (*kinds, since),
    )
    found: dict[str, Counter[str]] = {key: Counter() for key in ("button", "pick", "typed", "chat")}
    is_unlocked = find_unlocked(conn, config)
    for at, answer, answered_by, options_json, body, conversation_id in rows:
        if not is_unlocked(conversation_id):
            continue
        day = convert_ms_to_day(int(at), zone)
        if answered_by:
            found["chat"][day] += 1
            continue
        options = [str(o) for o in json.loads(options_json or "[]")]
        if answer not in options:
            found["typed"][day] += 1
            continue
        found["button"][day] += 1
        card = map_sections_to_card(map_body_to_sections(str(body or ""), options), options)
        if card and any(o["pick"] and o["label"] == answer for o in card["options"]):
            found["pick"][day] += 1
    return found


def map_answers_to_median_hours(
    conn: sqlite3.Connection, config: Config, since: int, zone: ZoneInfo | None
) -> dict[str, float]:
    kinds = sorted(OPEN_KINDS)
    waits: dict[str, list[float]] = {}
    is_unlocked = find_unlocked(conn, config)
    for created, answered, conversation_id in conn.execute(
        f"""
        SELECT created_at, answered_at, from_conversation FROM user_items
        WHERE kind IN ({",".join("?" * len(kinds))}) AND answered_at >= ?
        """,
        (*kinds, since),
    ):
        if not is_unlocked(conversation_id):
            continue
        waits.setdefault(convert_ms_to_day(int(answered), zone), []).append((int(answered) - int(created)) / 3_600_000)
    return {day: round(statistics.median(hours), 1) for day, hours in waits.items()}


def count_withdrawn_questions(
    conn: sqlite3.Connection, config: Config, since: int, zone: ZoneInfo | None
) -> Counter[str]:
    """Closed with no answer: its author withdrew it, or he dismissed it on the page."""
    kinds = sorted(OPEN_KINDS)
    rows = conn.execute(
        f"""
        SELECT resolved_at, from_conversation FROM user_items
        WHERE kind IN ({",".join("?" * len(kinds))}) AND answer IS NULL AND resolved_at >= ?
        """,
        (*kinds, since),
    )
    is_unlocked = find_unlocked(conn, config)
    return count_per_day((int(at) for at, conversation_id in rows if is_unlocked(conversation_id)), zone)


def count_answers_opened(conn: sqlite3.Connection, config: Config, since: int, zone: ZoneInfo | None) -> Counter[str]:
    kinds = sorted(ANSWER_KINDS)
    rows = conn.execute(
        f"""
        SELECT opened_at, from_conversation FROM user_items
        WHERE kind IN ({",".join("?" * len(kinds))}) AND opened_at >= ?
        """,
        (*kinds, since),
    )
    is_unlocked = find_unlocked(conn, config)
    return count_per_day((int(at) for at, conversation_id in rows if is_unlocked(conversation_id)), zone)


def count_published_prs(
    conn: sqlite3.Connection, config: Config, owner_prs: Iterable[str], since: int, zone: ZoneInfo | None
) -> Counter[str]:
    """Posts of the owner's own PRs (owner/repo#number, as GitHub names his), by the post's Slack ts: seen_at is when
    bridge first read it, and its first read took in the older posts; the channel carries colleagues' PRs too."""
    ignored = set(config.review_ignored_posts)
    his = {key.casefold() for key in owner_prs}
    stamps: list[int] = []
    for ts, repo, number in conn.execute("SELECT ts, repo, number FROM review_slack_posts"):
        if f"{repo}#{number}".casefold() not in his:
            continue
        try:
            at = int(float(ts) * 1000)
        except (TypeError, ValueError):
            continue
        if at >= since and ts not in ignored:
            stamps.append(at)
    return count_per_day(stamps, zone)


def count_owner_comments(conn: sqlite3.Connection, since: int, zone: ZoneInfo | None) -> Counter[str]:
    """The review queue's own verdict on who wrote each comment under the shared account."""
    rows = conn.execute("SELECT created_at FROM review_comments WHERE verdict = ? AND created_at >= ?", (HIS, since))
    return count_per_day((int(r[0]) for r in rows), zone)


def count_asks(conn: sqlite3.Connection, since: int, zone: ZoneInfo | None) -> dict[str, Counter[str]]:
    recorded = conn.execute("SELECT created_at FROM asks WHERE created_at >= ?", (since,))
    verified = conn.execute("SELECT at FROM ask_events WHERE state = 'verified' AND at >= ?", (since,))
    reopened = conn.execute(
        "SELECT at FROM ask_events WHERE state = 'open' AND note LIKE 'reopened:%' AND at >= ?", (since,)
    )
    return {
        "recorded": count_per_day((int(r[0]) for r in recorded), zone),
        "resolved": count_per_day(list_ask_resolutions(conn, since), zone),
        "verified": count_per_day((int(r[0]) for r in verified), zone),
        "reopened": count_per_day((int(r[0]) for r in reopened), zone),
    }


def list_ask_resolutions(conn: sqlite3.Connection, since: int) -> list[int]:
    """When an ask became verified or closed from any other state: closing a verified ask resolves it once, and an
    ask reopened and resolved again counts again."""
    resolved: dict[int, bool] = {}
    found: list[int] = []
    for ask_id, at, state in conn.execute(
        "SELECT ask_id, at, state FROM ask_events WHERE state IS NOT NULL ORDER BY at, id"
    ):
        done = state in ("verified", "closed")
        if done and not resolved.get(int(ask_id)) and int(at) >= since:
            found.append(int(at))
        resolved[int(ask_id)] = done
    return found


def count_prs(prs: Iterable[OwnerPr], since: int, zone: ZoneInfo | None) -> dict[str, Counter[str]]:
    """loc_written: the size of each PR opened that day, as it is now; loc_merged: of each PR merged that day."""
    found: dict[str, Counter[str]] = {k: Counter() for k in ("opened", "merged", "closed", "loc_written", "loc_merged")}
    for pr in prs:
        if pr.created_at >= since:
            day = convert_ms_to_day(pr.created_at, zone)
            found["opened"][day] += 1
            found["loc_written"][day] += pr.loc
        if pr.merged_at is not None and pr.merged_at >= since:
            day = convert_ms_to_day(pr.merged_at, zone)
            found["merged"][day] += 1
            found["loc_merged"][day] += pr.loc
        elif pr.merged_at is None and pr.closed_at is not None and pr.closed_at >= since:
            found["closed"][convert_ms_to_day(pr.closed_at, zone)] += 1
    return found


def map_node_to_owner_pr(
    node: Any, excluded: tuple[str, ...], core_refusal: Callable[[], str | None]
) -> tuple[str, OwnerPr]:
    """A PR with over 100 files gets them all, as the review queue reads them, or a lockfile past the first 100 would
    count as code. Those pages spend the REST quota, so the gh guard's check comes first."""
    repo, number = str(node["repository"]["nameWithOwner"]), int(node["number"])
    key = f"{repo}#{number}"
    block: Any = node.get("files") or {}
    files: list[Any] = block.get("nodes") or []
    page: Any = block.get("pageInfo") or {}
    if page.get("hasNextPage"):
        if (refusal := core_refusal()) is not None:
            raise GitHubError(refusal)
        files = review_github.fetch_all_files(repo, number)
    loc = map_files_to_loc(int(node["additions"]), int(node["deletions"]), files, excluded)
    created = map_iso_to_ms(node["createdAt"])
    if created is None:
        raise GitHubError(f"no createdAt on {key}")
    return key, OwnerPr(created, map_iso_to_ms(node.get("mergedAt")), map_iso_to_ms(node.get("closedAt")), loc)


def convert_ms_to_search_time(at: int) -> str:
    return datetime.fromtimestamp(at / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def search_owner_prs(
    config: Config, qualifier: str, core_refusal: Callable[[], str | None]
) -> tuple[dict[str, OwnerPr], bool]:
    """PRs by review_author in any repo matching the qualifier, and whether GitHub's 1000-result cap cut them."""
    query = f"is:pr author:{config.review_author} {qualifier}"
    excluded = list_loc_excluded(config)
    prs: dict[str, OwnerPr] = {}
    after: str | None = None
    total = 0
    while True:
        args = ["api", "graphql", "-f", f"query={_PRS_QUERY}", "-f", f"q={query}"]
        if after:
            args += ["-f", f"after={after}"]
        try:
            search: Any = json.loads(review_github.run_gh(args))["data"]["search"]
            prs.update(map_node_to_owner_pr(n, excluded, core_refusal) for n in search["nodes"] if n)
            total = int(search["issueCount"])
            more = bool(search["pageInfo"]["hasNextPage"])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise GitHubError(f"unexpected answer from GitHub: {type(exc).__name__}") from exc
        if not more:
            break
        after = str(search["pageInfo"]["endCursor"])
    return prs, total > SEARCH_CAP


def fetch_owner_prs(
    config: Config, since: int, now: int, core_refusal: Callable[[], str | None]
) -> tuple[dict[str, OwnerPr], list[str]]:
    """Every PR updated since `since`: those created since then, a window at a time so no search reaches the cap,
    and older ones updated since. Returns the PRs and the searches the cap cut."""
    bounds = [*range(since, now, WINDOW_DAYS * 24 * 3_600_000), now + 3_600_000]
    qualifiers = [
        f"created:{convert_ms_to_search_time(start)}..{convert_ms_to_search_time(end - 1000)}"
        for start, end in itertools.pairwise(bounds)
    ]
    qualifiers.append(f"created:<{convert_ms_to_search_time(since)} updated:>={convert_ms_to_search_time(since)}")
    prs: dict[str, OwnerPr] = {}
    capped: list[str] = []
    for qualifier in qualifiers:
        found, cut = search_owner_prs(config, qualifier, core_refusal)
        prs.update(found)
        if cut:
            capped.append(qualifier)
    return prs, capped


def map_config_to_identity(config: Config) -> list[str]:
    return [config.review_author.casefold(), *sorted(list_loc_excluded(config))]


def _int_or_none(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise TypeError("not an int")


def read_pr_cache(path: Path) -> PrCache:
    """A file that is missing, not JSON or not in this shape reads as no cache."""
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
        prs: dict[str, OwnerPr] = {}
        for key, row in raw["prs"].items():
            created, merged, closed, loc = (_int_or_none(value) for value in row)
            if created is None or loc is None:
                raise TypeError("no created_at or loc")
            prs[str(key)] = OwnerPr(created, merged, closed, loc)
        parts: list[Any] = raw.get("identity") or []
        identity = [str(part) for part in parts]
        return PrCache(
            prs,
            _int_or_none(raw.get("fetched_at")),
            _int_or_none(raw.get("tried_at")),
            _int_or_none(raw.get("since_ms")),
            identity,
            None if raw.get("error") is None else str(raw["error"]),
            None if raw.get("incomplete") is None else str(raw["incomplete"]),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return PrCache()


def write_pr_cache(path: Path, cache: PrCache) -> None:
    raw = {
        "fetched_at": cache.fetched_at,
        "tried_at": cache.tried_at,
        "since_ms": cache.since_ms,
        "identity": cache.identity,
        "error": cache.error,
        "incomplete": cache.incomplete,
        "prs": {k: [p.created_at, p.merged_at, p.closed_at, p.loc] for k, p in cache.prs.items()},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(raw), encoding="utf-8")
    os.replace(tmp, path)


def find_graphql_refusal(
    reserve: int, fetch: Callable[[], CoreQuota | None] = lambda: read_quota("graphql")
) -> str | None:
    """The search spends GraphQL points, a bucket apart from the REST quota the gh guard keeps."""
    if reserve <= 0:
        return None
    quota = fetch()
    if quota is None or quota.remaining >= reserve:
        return None
    when = datetime.fromtimestamp(quota.reset_at, UTC).strftime("%H:%M")
    return f"GraphQL quota {quota.remaining}/{quota.limit} < {reserve} reserve, resets {when} UTC"


class PrStore:
    """The owner's PRs, from a cache file and kept in memory: a page reads what is there, and a read of GitHub runs
    in the background at most once an hour, failed or not, even when the file cannot be written; only a bug in
    the read lets the next page try again."""

    def __init__(
        self,
        path: Path,
        quota_refusal: Callable[[int], str | None] = find_graphql_refusal,
        core_refusal: Callable[[int], str | None] = find_quota_refusal,
    ) -> None:
        self.path = path
        self._quota_refusal = quota_refusal
        self._core_refusal = core_refusal
        self._cache: PrCache | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _load(self, config: Config) -> PrCache:
        if self._cache is None:
            self._cache = read_pr_cache(self.path)
        identity = map_config_to_identity(config)
        if self._cache.identity != identity:
            self._cache = PrCache(identity=identity)
        return self._cache

    def view(self, config: Config, since: int, now: int) -> PrCache:
        if not config.review_author:
            return PrCache(error="review_author is not set")
        with self._lock:
            cache = self._load(config)
            due = cache.tried_at is None or now - cache.tried_at >= PR_REFRESH_MS
            if due and (self._thread is None or not self._thread.is_alive()):
                cache.tried_at = now
                self._thread = threading.Thread(target=self.refresh_or_log, args=(config, since, now), daemon=True)
                self._thread.start()
            thread = self._thread
        if thread is not None and cache.fetched_at is None:
            thread.join(FIRST_WAIT_S)
        with self._lock:
            cache = self._load(config)
            return PrCache(
                dict(cache.prs),
                cache.fetched_at,
                cache.tried_at,
                cache.since_ms,
                cache.identity,
                cache.error,
                cache.incomplete,
                cache.write_error,
                loading=thread is not None and thread.is_alive(),
            )

    def refresh_or_log(self, config: Config, since: int, now: int) -> None:
        """A bug in a read shows in the page header and errors.log, and the next page load tries again."""
        try:
            self.refresh(config, since, now)
        except Exception as exc:
            log_error("owner stats", traceback.format_exc())
            with self._lock:
                cache = self._load(config)
                cache.error = f"read failed: {type(exc).__name__}: {exc}"[:300]
                cache.tried_at = None

    def refresh(self, config: Config, since: int, now: int) -> None:
        """The first read, or one after an incomplete or differently configured one, covers everything since
        `since`; later ones only PRs updated since a day before the last good read."""
        with self._lock:
            cache = self._load(config)
            cache.tried_at = now
            full = cache.fetched_at is None or cache.since_ms != since
            last = cache.fetched_at
        error: str | None = self._quota_refusal(config.gh_quota_reserve)

        def core_refusal() -> str | None:
            return self._core_refusal(config.gh_quota_reserve)

        fetched: dict[str, OwnerPr] = {}
        capped: list[str] = []
        if error is None:
            try:
                with bound_gh_round(REFRESH_BUDGET_S):
                    if full or last is None:
                        fetched, capped = fetch_owner_prs(config, since, now, core_refusal)
                    else:
                        found, cut = search_owner_prs(
                            config, f"updated:>={convert_ms_to_search_time(last - 24 * 3_600_000)}", core_refusal
                        )
                        fetched, capped = found, ["recent updates"] if cut else []
            except GitHubError as exc:
                error = str(exc)
            except RoundOver:
                error = f"GitHub read took over {REFRESH_BUDGET_S} s and stopped"
        with self._lock:
            cache = self._load(config)
            cache.tried_at = now
            if error is not None:
                cache.error = error
            else:
                cache.prs = fetched if full else {**cache.prs, **fetched}
                cache.fetched_at, cache.error = now, None
                # A cut search, full or not, means the next read is full; only an uncut full one clears the warning.
                if capped:
                    cache.since_ms = None
                    cache.incomplete = f"GitHub's {SEARCH_CAP}-result cap cut {', '.join(capped)}"
                elif full:
                    cache.since_ms, cache.incomplete = since, None
            try:
                write_pr_cache(self.path, cache)
                cache.write_error = None
            except OSError as exc:
                cache.write_error = f"cache not saved: {exc.strerror or type(exc).__name__}"


def list_days(first_day: str, last_day: str) -> list[str]:
    day = datetime.strptime(first_day, "%Y-%m-%d")
    end = datetime.strptime(last_day, "%Y-%m-%d")
    days: list[str] = []
    while day <= end:
        days.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return days


def map_counts_to_values(counts: dict[str, float], days: list[str]) -> list[float | None]:
    """None before the source's first day: no record yet, which is not a zero."""
    first = min((d for d, v in counts.items() if v), default=None)
    return [None if first is None or day < first else counts.get(day, 0) for day in days]


def map_measures_to_values(measures: dict[str, float], days: list[str]) -> list[float | None]:
    """A measure, not a count: a day without one is blank and a measured 0 stays 0."""
    return [measures.get(day) for day in days]


def map_value_to_shown(value: float | None, unit: str) -> float | None:
    """Lines of code are counted one by one and shown in thousands; tokens in millions."""
    return None if value is None else round(value / {"kloc": 1000, "mtok": 1_000_000}.get(unit, 1), 2)


def map_config_to_zone(config: Config) -> ZoneInfo | None:
    return ZoneInfo(config.work_timezone) if config.work_timezone else None


def convert_day_to_ms(day: str, zone: ZoneInfo | None) -> int:
    """The day's first moment in the zone."""
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=zone).timestamp() * 1000)


def list_stats_days(conn: sqlite3.Connection, zone: ZoneInfo | None, now: int) -> list[str]:
    """From the day of the first message to today."""
    row = conn.execute("SELECT min(created_at) FROM messages").fetchone()
    first_day = convert_ms_to_day(int(row[0]) if row and row[0] is not None else now, zone)
    return list_days(first_day, convert_ms_to_day(now, zone))


def list_stats_lines(conn: sqlite3.Connection, config: Config) -> list[dict[str, object]]:
    """Every line of the stats page in its order, without its values."""
    names = [(config.assistant_handle, config.assistant_handle.capitalize())]
    names += [(lead.name, lead.display_name) for lead in list_leads(conn)]
    names.append((OTHER, "Other tabs"))
    lines = [("Messages", "msg_all", "all", "count", True)]
    lines += [("Messages", f"msg_{name}", label, "count", False) for name, label in names]
    lines += [
        ("Questions", "q_answered", "answered", "count", True),
        ("Questions", "q_button", "Answered by a button", "count", False),
        ("Questions", "q_pick", "…the recommended answer", "count", False),
        ("Questions", "q_typed", "Answered in your words", "count", False),
        ("Questions", "q_chat", f"Settled in chat with {names[0][1]}", "count", False),
        ("Questions", "q_withdrawn", "Withdrawn or dismissed", "count", False),
        ("Questions", "q_hours", "Median hours to answer", "hours", False),
        ("Questions", "a_opened", "Answers opened", "count", False),
        ("Asks", "asks_recorded", "recorded", "count", True),
        ("Asks", "asks_resolved", "Resolved (verified or closed)", "count", False),
        ("Asks", "asks_verified", "Verified", "count", False),
        ("Asks", "asks_reopened", "Reopened", "count", False),
        ("PRs", "pr_merged", "merged", "count", True),
        ("PRs", "pr_published", "Published for review", "count", False),
        ("PRs", "pr_opened", "Opened", "count", False),
        ("PRs", "pr_closed", "Closed unmerged", "count", False),
        ("Lines of code", "loc_merged", "merged", "kloc", True),
        ("Lines of code", "loc_written", "Written (PRs opened)", "kloc", False),
        ("Comments", "comments", "yours, on PRs", "count", True),
    ]
    return [
        {"key": key, "group": group, "label": label, "unit": unit, "main": main}
        for group, key, label, unit, main in lines
    ]


def count_stats(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    read: Callable[[Path], list[Prompt]],
    load_prs: Callable[[int], PrCache],
) -> dict[str, object]:
    """The page's data with each value as counted, lines of code one by one."""
    zone = map_config_to_zone(config)
    days = list_stats_days(conn, zone, now)
    since = convert_day_to_ms(days[0], zone)
    transcripts = find_transcripts(conn, since)
    recipients = {str(r[0]) for r in conn.execute("SELECT DISTINCT conversation_id FROM message_recipients")}
    agents = map_conversations_to_agents(conn, config, set(transcripts) | recipients)
    typing = AgentTyping(conn, max(since, now - TRANSCRIPT_KEEP_DAYS * 24 * 3_600_000))
    typed = count_tab_prompts(transcripts, agents, read, typing, since, zone)
    posted, posted_total = count_dashboard_messages(conn, config, agents, since, zone)
    total: Counter[str] = Counter(posted_total)
    for found in typed.values():
        total.update(found)
    counts: dict[str, dict[str, float]] = {"msg_all": dict(total)}
    names = [config.assistant_handle, *(lead.name for lead in list_leads(conn)), OTHER]
    for name in names:
        counts[f"msg_{name}"] = dict(typed.get(name, Counter()) + posted.get(name, Counter()))
    answers = count_answers(conn, config, since, zone)
    counts["q_answered"] = dict(answers["button"] + answers["typed"] + answers["chat"])
    for kind in ("button", "pick", "typed", "chat"):
        counts[f"q_{kind}"] = dict(answers[kind])
    counts["q_withdrawn"] = dict(count_withdrawn_questions(conn, config, since, zone))
    counts["a_opened"] = dict(count_answers_opened(conn, config, since, zone))
    for kind, found in count_asks(conn, since, zone).items():
        counts[f"asks_{kind}"] = dict(found)
    cache = load_prs(since)
    prs = count_prs(cache.prs.values(), since, zone)
    published = count_published_prs(conn, config, cache.prs, since, zone) if cache.fetched_at else Counter[str]()
    counts["pr_published"] = dict(published)
    for kind in ("merged", "opened", "closed"):
        counts[f"pr_{kind}"] = dict(prs[kind])
    counts["loc_merged"], counts["loc_written"] = dict(prs["loc_merged"]), dict(prs["loc_written"])
    counts["comments"] = dict(count_owner_comments(conn, since, zone))
    hours = map_answers_to_median_hours(conn, config, since, zone)
    kept_from = convert_ms_to_day(now - TRANSCRIPT_KEEP_DAYS * 24 * 3_600_000, zone)
    lines = list_stats_lines(conn, config)
    for line in lines:
        key = str(line["key"])
        values = map_measures_to_values(hours, days) if key == "q_hours" else map_counts_to_values(counts[key], days)
        if line["group"] == "Messages":
            values = [None if day < kept_from else value for day, value in zip(days, values, strict=True)]
        line["values"] = values
    return {
        "days": days,
        "lines": lines,
        "author": config.review_author,
        "github": {
            "fetched_at": cache.fetched_at,
            "error": cache.error,
            "incomplete": cache.incomplete,
            "write_error": cache.write_error,
            "loading": cache.loading,
            "prs": len(cache.prs),
        },
        "transcripts": len(transcripts),
        "agent_typed": {
            "since": None if typing.first_at is None else convert_ms_to_day(typing.first_at, zone),
            "left_out": typing.left_out,
        },
    }


def map_db_to_stats(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    read: Callable[[Path], list[Prompt]],
    load_prs: Callable[[int], PrCache],
) -> dict[str, object]:
    stats = count_stats(conn, config, now, read, load_prs)
    for line in cast(list[dict[str, Any]], stats["lines"]):
        line["values"] = [map_value_to_shown(value, line["unit"]) for value in line["values"]]
    return stats


def find_oldest_transcript_at() -> int | None:
    """When the oldest transcript on disk was last written. Claude Code deletes a transcript by its last write, so one
    it deleted held nothing later than this."""
    try:
        times = [path.stat().st_mtime for path in claude_projects_dir().glob("*/*.jsonl")]
    except OSError:
        return None
    return int(min(times) * 1000) if times else None


def record_daily_stats(
    conn: sqlite3.Connection, config: Config, stats: dict[str, object], now: int, oldest_transcript_at: int | None
) -> None:
    """Writes each line's counted value for each day its source still fully covers; a day with no value has no row.
    Every line's day freezes an hour after it ends: its value stays for good and is never rewritten or deleted.
    A day with no value has no row, so a late value can still fill it. PRs and lines of code freeze a day only if
    GitHub was read after that hour and the read was complete; an early or capped read leaves the day open.
    Messages cover only the days that start after the oldest transcript on disk, or from yesterday."""
    zone = map_config_to_zone(config)
    days = cast(list[str], stats["days"])
    github = cast(dict[str, Any], stats["github"])
    github_fetched_at = cast(int | None, github["fetched_at"])
    github_complete = github["incomplete"] is None
    day_starts = [convert_day_to_ms(day, zone) for day in days]
    day_after = (datetime.strptime(days[-1], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    day_ends = [*day_starts[1:], convert_day_to_ms(day_after, zone)]
    # Claude Code keeps a transcript 30 days by default; taken as two at least, yesterday is always whole.
    yesterday = (datetime.strptime(days[-1], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    messages_from = convert_day_to_ms(yesterday, zone)
    if oldest_transcript_at is not None:
        messages_from = min(messages_from, oldest_transcript_at)
    written: list[tuple[str, str, float, int, int]] = []
    blank: list[tuple[str, str]] = []
    for line in cast(list[dict[str, Any]], stats["lines"]):
        group, key = str(line["group"]), str(line["key"])
        if group in ("PRs", "Lines of code") and github_fetched_at is None:
            continue
        values = cast(list[float | None], line["values"])
        for day, start, end, value in zip(days, day_starts, day_ends, values, strict=True):
            if group == "Messages" and start < messages_from:
                continue
            if value is None:
                blank.append((day, key))
                continue
            frozen_at = end + FREEZE_DAY_AFTER_MS
            from_github = group in ("PRs", "Lines of code")
            frozen = now >= frozen_at and (
                not from_github or (github_complete and (github_fetched_at or 0) >= frozen_at)
            )
            written.append((day, key, float(value), now, int(frozen)))
    conn.executemany("DELETE FROM daily_stats WHERE day = ? AND line_key = ? AND frozen = 0", blank)
    conn.executemany(
        """
        INSERT INTO daily_stats (day, line_key, value, recorded_at, frozen) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (day, line_key) DO UPDATE
        SET value = excluded.value, recorded_at = excluded.recorded_at, frozen = excluded.frozen
        WHERE daily_stats.frozen = 0
        """,
        written,
    )


STATS_PAGE_TEXTS_FROM_DAILY_STATS = (
    (
        "Claude Code keeps transcripts 180 days, so these lines cover the last 180 days of logs, and older days blank "
        "out as their logs are deleted.",
        "Each day's count is kept for good an hour after the day ends, so it stays when Claude Code deletes its "
        "transcripts. Days whose transcripts were gone before recording began are blank.",
    ),
    (
        "Loading GitHub: the PR and code lines fill in on reload.",
        "Loading GitHub: the PR and code lines fill in at the next recording, within 30 minutes.",
    ),
    (
        "agents' included, read from GitHub at most hourly.",
        "agents' included, from GitHub, read at most hourly. Every line's day is kept for good an hour after it ends; "
        "for these two only if GitHub was read after that hour, and a PR GitHub stops returning later stays in the "
        "days kept.",
    ),
    (
        "written is the PRs opened that day at their size now,",
        "written is the PRs opened that day at their size when the day froze, an hour after it ended; today's is "
        "their size now,",
    ),
)
"""The stats page's texts that say how its numbers are read, and what they say when the page reads daily_stats."""


def convert_stats_page_to_daily_stats(page: str) -> str:
    for today, recorded in STATS_PAGE_TEXTS_FROM_DAILY_STATS:
        page = page.replace(today, recorded)
    return page


def map_daily_stats_to_page(
    conn: sqlite3.Connection, config: Config, now: int, page_header: dict[str, object], period: str = "day"
) -> dict[str, object]:
    """The page's data from the daily_stats table alone; a day with no record is blank. page_header: what the last
    recording read from GitHub and the transcripts. Days start at the first message or the first recorded day, as
    token counts can be recorded for days before any message. period: day, week or month, as STATS_PERIODS; for a
    week or a month, days holds each period's first day."""
    days = list_stats_days(conn, map_config_to_zone(config), now)
    first_recorded_day = conn.execute("SELECT min(day) FROM daily_stats").fetchone()[0]
    if first_recorded_day is not None and str(first_recorded_day) < days[0]:
        days = list_days(str(first_recorded_day), days[-1])
    recorded = {
        (str(day), str(key)): float(value)
        for day, key, value in conn.execute("SELECT day, line_key, value FROM daily_stats WHERE day >= ?", (days[0],))
    }
    lines = list_stats_lines(conn, config)
    for line in lines:
        line["values"] = [recorded.get((day, str(line["key"]))) for day in days]
    lines += map_daily_stats_to_token_lines(recorded, days)
    page: dict[str, object] = {"period": "day", "days": days, "period_labels": [day[5:] for day in days]}
    if period != "day":
        page, lines = map_day_page_to_period_page(days, lines, period)
    for line in lines:
        values = cast(list[float | None], line["values"])
        line["values"] = [map_value_to_shown(value, str(line["unit"])) for value in values]
    return {**page, "lines": lines, "author": config.review_author, **page_header}


STATS_PERIODS = ("day", "week", "month")
NOT_SUMMED_LINE_KEYS = frozenset({"q_hours"})
"""A median per day: a week's median cannot be made from them, so the line is left out of weeks and months."""


def list_period_days(start: str, period: str) -> list[str]:
    """Every day of the week, from Sunday, or of the calendar month that starts on start."""
    first = date.fromisoformat(start)
    if period == "week":
        last = first + timedelta(days=6)
    else:
        last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return list_days(first.isoformat(), last.isoformat())


def map_day_to_period_start(day: str, period: str) -> str:
    when = date.fromisoformat(day)
    if period == "week":
        return (when - timedelta(days=(when.weekday() + 1) % 7)).isoformat()
    return when.replace(day=1).isoformat()


def map_period_to_label(start: str, period: str, today: str) -> str:
    days = list_period_days(start, period)
    first, last = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    label = f"{first:%b} {first.day} - {last:%b} {last.day}" if period == "week" else f"{first:%b %Y}"
    return f"{label}, to date" if today <= days[-1] else label


def map_day_page_to_period_page(
    days: list[str], lines: list[dict[str, object]], period: str
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Each line's day values summed per week or month, unscaled. A period's days up to today that are blank or before
    the page's first day are counted in the line's blank_days, so a sum over part of a period shows as such."""
    today = days[-1]
    starts = sorted({map_day_to_period_start(day, period) for day in days})
    days_by_period = [[day for day in list_period_days(start, period) if day <= today] for start in starts]
    day_index = {day: n for n, day in enumerate(days)}
    period_lines: list[dict[str, object]] = []
    for line in lines:
        if line["key"] in NOT_SUMMED_LINE_KEYS:
            continue
        values = cast(list[float | None], line["values"])
        sums: list[float | None] = []
        blank_days: list[int] = []
        for in_period in days_by_period:
            found = [v for day in in_period if day in day_index and (v := values[day_index[day]]) is not None]
            sums.append(sum(found) if found else None)
            blank_days.append(len(in_period) - len(found))
        period_lines.append({**line, "values": sums, "blank_days": blank_days})
    page: dict[str, object] = {
        "period": period,
        "days": starts,
        "period_labels": [map_period_to_label(start, period, today) for start in starts],
        "period_days": [len(in_period) for in_period in days_by_period],
    }
    return page, period_lines


TOKEN_KINDS = ("input", "cache_creation", "cache_read", "output")
"""New input, cache writes and output are the new tokens; cache reads are context sent again."""
_ENGINE_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
_MODEL_RE = re.compile(r"[\w.:@/-]{1,100}")


@dataclass(frozen=True)
class DayTokens:
    """One engine's and model's tokens on one day, as `guild stats record-tokens` reads them."""

    day: str
    engine: str
    model: str
    counts: tuple[int, int, int, int]
    """In TOKEN_KINDS order."""


def map_json_to_day_tokens(text: str) -> list[DayTokens]:
    """A JSON list of {day, engine, model, input, cache_creation, cache_read, output}; ValueError says what is wrong."""
    try:
        raw: Any = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"not JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError("expected a JSON list of objects")
    found: list[DayTokens] = []
    seen: set[tuple[str, str, str]] = set()
    for n, item in enumerate(cast(list[Any], raw)):
        if not isinstance(item, dict):
            raise ValueError(f"item {n}: not an object")
        row = cast(dict[str, Any], item)
        day, engine, model = row.get("day"), row.get("engine"), row.get("model")
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError(f"item {n}: day must be YYYY-MM-DD")
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"item {n}: no such day {day}") from exc
        if not isinstance(engine, str) or not _ENGINE_RE.fullmatch(engine):
            raise ValueError(f"item {n}: engine must be a lowercase name, such as claude or codex")
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model):
            raise ValueError(f"item {n}: model must be a name without spaces")
        counts: list[int] = []
        for kind in TOKEN_KINDS:
            value = row.get(kind)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"item {n}: {kind} must be a whole number, 0 or more")
            counts.append(value)
        if (day, engine, model) in seen:
            raise ValueError(f"item {n}: {day} {engine} {model} comes twice")
        seen.add((day, engine, model))
        found.append(DayTokens(day, engine, model, (counts[0], counts[1], counts[2], counts[3])))
    return found


def record_daily_tokens(
    conn: sqlite3.Connection, config: Config, day_tokens: list[DayTokens], now: int
) -> tuple[list[str], list[str]]:
    """Each day given replaces that day's token rows: the input is whole for its days. A day freezes, as Messages do,
    an hour after it ends; a frozen day is left as it is. Returns the days written and the frozen days left."""
    zone = map_config_to_zone(config)
    by_day: dict[str, list[DayTokens]] = {}
    for item in day_tokens:
        by_day.setdefault(item.day, []).append(item)
    frozen_days = {
        str(r[0])
        for r in conn.execute("SELECT DISTINCT day FROM daily_stats WHERE frozen = 1 AND line_key LIKE 'tokens:%'")
    }
    written: list[str] = []
    for day, items in sorted(by_day.items()):
        if day in frozen_days:
            continue
        day_after = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        frozen = now >= convert_day_to_ms(day_after, zone) + FREEZE_DAY_AFTER_MS
        conn.execute("DELETE FROM daily_stats WHERE day = ? AND line_key LIKE 'tokens:%'", (day,))
        conn.executemany(
            "INSERT INTO daily_stats (day, line_key, value, recorded_at, frozen) VALUES (?, ?, ?, ?, ?)",
            [
                (day, f"tokens:{item.engine}:{item.model}:{kind}", float(value), now, int(frozen))
                for item in items
                for kind, value in zip(TOKEN_KINDS, item.counts, strict=True)
            ],
        )
        written.append(day)
    return written, sorted(frozen_days & set(by_day))


def map_daily_stats_to_token_lines(recorded: dict[tuple[str, str], float], days: list[str]) -> list[dict[str, object]]:
    """The Tokens group from the token rows: new tokens in all, output, cache reads, then new tokens per engine and
    per model. A day with no token row is blank."""
    sums: dict[str, Counter[str]] = {
        "tokens_new": Counter(),
        "tokens_output": Counter(),
        "tokens_cache_read": Counter(),
    }
    engines: set[str] = set()
    models: set[tuple[str, str]] = set()
    recorded_days: set[str] = set()
    for (day, key), value in recorded.items():
        if not key.startswith("tokens:"):
            continue
        _, engine, *model_parts, kind = key.split(":")
        model = ":".join(model_parts)
        recorded_days.add(day)
        engines.add(engine)
        models.add((engine, model))
        if kind == "cache_read":
            sums["tokens_cache_read"][day] += int(value)
            continue
        for line_key in ("tokens_new", f"tokens_new:{engine}", f"tokens_new:{engine}:{model}"):
            sums.setdefault(line_key, Counter())[day] += int(value)
        if kind == "output":
            sums["tokens_output"][day] += int(value)
    if not recorded_days:
        return []
    lines = [
        ("tokens_new", "new tokens", True),
        ("tokens_output", "Output", False),
        ("tokens_cache_read", "Cache reads", False),
        *((f"tokens_new:{p}", f"{p.capitalize()}: new tokens", False) for p in sorted(engines)),
        *((f"tokens_new:{p}:{m}", f"{m}: new tokens", False) for p, m in sorted(models)),
    ]
    return [
        {
            "key": key,
            "group": "Tokens",
            "label": label,
            "unit": "mtok",
            "main": main,
            "values": [float(sums[key][day]) if day in recorded_days else None for day in days],
        }
        for key, label, main in lines
    ]
