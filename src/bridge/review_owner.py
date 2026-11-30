import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bridge.config import Config
from bridge.domains import find_domain_owner, find_issue_keys
from bridge.leads import find_lead_of, is_conversation_locked, list_leads
from bridge.registry import record_tab_parent

_ISSUE_KEY_RE = re.compile(r"\b[A-Z]{2,}-\d+\b")


@dataclass(frozen=True)
class Owner:
    handle: str
    conversation_id: str
    surface: str | None
    lead: str | None
    via: str
    """claim, branch, ref, lead or pushed: how the session was found."""


def record_tab_parents(conn: sqlite3.Connection, tree: dict[str, Any] | None) -> None:
    """A worker's lead must stay known after its tab is gone from agterm's tree."""
    workspaces: Any = (tree or {}).get("workspaces") or []
    for workspace in workspaces:
        tabs: Any = workspace.get("sessions") or []
        for tab in tabs:
            if tab.get("parent"):
                record_tab_parent(conn, str(tab.get("id")), str(tab["parent"]))


def find_owner(
    conn: sqlite3.Connection, config: Config, ref: str, repo: str, head: str, owned_only: bool = False
) -> Owner | None:
    """Who every notice about the PR goes to. The session that owns the PR keeps it while it holds the PR's claim or
    has a live lead, itself included: a lead's work stays its own in any domain. Else, when an issue its title or
    branch names is in one lead's domains, a lead decides: the live one that declared the PR or its issue its own,
    else that domain's; the owner keeps it only when it is under that lead, and no one has it while that lead is not
    live. Without such a domain, the owner, or not owned_only, the best guess at one."""
    owner = _find_owning_session(conn, config, ref, repo, head)
    if owner is not None and (owner.via == "claim" or _has_live_lead(conn, config, owner)):
        return owner
    if owner is None and not owned_only:
        owner = _guess_session_owner(conn, config, ref, repo, head)
    row = conn.execute("SELECT title FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    keys = find_issue_keys(config, f"{row['title'] if row else ''} {head}")
    domains = [found for key in sorted(keys) if (found := find_domain_owner(conn, key)) is not None]
    if len({d.lead.name for d in domains}) != 1:
        return owner
    declared = _find_declared_lead(conn, config, ref, head, set() if owned_only else keys)
    domain = domains[0].lead
    if owner is not None and find_lead_of(conn, owner.surface)[1] == (declared or domain).surface:
        return owner
    return declared or map_lead_to_owner(conn, config, domain.surface, domain.display_name)


def _has_live_lead(conn: sqlite3.Connection, config: Config, owner: Owner) -> bool:
    display, surface = find_lead_of(conn, owner.surface)
    return surface is not None and map_lead_to_owner(conn, config, surface, display) is not None


def _find_declared_lead(conn: sqlite3.Connection, config: Config, ref: str, head: str, keys: set[str]) -> Owner | None:
    """The live lead that said the PR is its own: whose work names the PR, else the lead above a live session holding
    the claim of an issue in keys, else the one lead whose work names such an issue. A lead's scope is not such a
    word: it is a wider area, as a domain is."""
    declared = _find_lead_from_work(conn, config, ref, head, by_issue=False)
    if declared is not None:
        return declared
    issues = {f"issue:{key}" for key in keys}
    for issue in sorted(issues):
        claimed = _find_owner_from_claim(conn, config, issue)
        display, surface = find_lead_of(conn, claimed[0]["surface"]) if claimed else (None, None)
        if surface is not None and (lead := map_lead_to_owner(conn, config, surface, display)) is not None:
            return lead
    named = {
        str(chunk["lead"])
        for chunk in conn.execute("SELECT lead, refs FROM lead_work WHERE done_at IS NULL")
        if issues & {str(r) for r in json.loads(str(chunk["refs"]))}
    }
    found = [lead for lead in list_leads(conn) if lead.name in named]
    return map_lead_to_owner(conn, config, found[0].surface, found[0].display_name) if len(found) == 1 else None


def _find_owning_session(conn: sqlite3.Connection, config: Config, ref: str, repo: str, head: str) -> Owner | None:
    """The session that owns the PR: the live one holding its claim, a lead whose declared work names the PR, the live
    one that committed or pushed to its branch (on it first, else the latest writer), an ended one that did. A live
    worker keeps its PR's notices, since it fixes what they ask; an ended one hands them to the lead that ran it. A
    locked tab is never an owner, and neither is the assistant, who mentions every PR and owns none."""
    claimed = _find_owner_from_claim(conn, config, ref)
    side_task_lead = _find_lead_over_side_task(conn, config, claimed[0], repo, head) if claimed else None
    if claimed is not None and side_task_lead is None:
        return _map_session_to_owner(conn, *claimed)
    declared = _find_lead_from_work(conn, config, ref, head, by_issue=False)
    if declared is not None:
        return declared
    writers = [
        row
        for row in conn.execute(
            """
            SELECT i.conversation_id, i.surface, i.branch, i.repo AS own_repo,
                   coalesce(nullif(w.repo, ''), i.repo) AS repo, s.handle
            FROM review_branch_writes w
            JOIN instances i ON i.conversation_id = w.conversation_id AND i.ended_at IS NULL
            JOIN surfaces s ON s.surface = i.surface
            WHERE w.branch = ? AND s.handle IS NOT NULL
            ORDER BY w.at DESC, coalesce(i.last_activity_at, 0) DESC
            """,
            (head,),
        )
        if _is_writer_in_repo(config, row["repo"], repo) and _may_own(conn, config, row)
    ]
    # A writer whose own checkout is on the branch is on it now; a same-named branch of another repo is not.
    on_it = [r for r in writers if r["branch"] == head and _is_writer_in_repo(config, r["own_repo"], repo)]
    if writers:
        return _map_session_to_owner(conn, (on_it or writers)[0], "branch")
    if side_task_lead is not None:
        return side_task_lead
    return _find_lead_of_ended_writer(conn, config, ref, repo, head, wrote=True)


def _guess_session_owner(conn: sqlite3.Connection, config: Config, ref: str, repo: str, head: str) -> Owner | None:
    """For a PR no session owns: a lead whose work or scope names its issue, then an ended session that sat on its
    branch and named it, the live session that mentioned it last, an ended one."""
    by_issue = _find_lead_from_work(conn, config, ref, head, by_issue=True)
    if by_issue is not None:
        return by_issue
    on_branch = _find_lead_of_ended_writer(conn, config, ref, repo, head, wrote=False)
    if on_branch is not None:
        return on_branch
    for row in conn.execute(
        """
        SELECT i.conversation_id, i.surface, s.handle FROM refs r
        JOIN instances i ON i.conversation_id = r.conversation_id AND i.ended_at IS NULL
        JOIN surfaces s ON s.surface = i.surface
        WHERE r.ref = ? AND s.handle IS NOT NULL
        ORDER BY r.last_seen_at DESC
        """,
        (ref,),
    ):
        if _may_own(conn, config, row):
            return _map_session_to_owner(conn, row, "ref")
    for row in conn.execute(
        """
        SELECT i.surface, r.conversation_id FROM refs r
        JOIN conversations c ON c.conversation_id = r.conversation_id
        JOIN instances i ON i.instance_id = c.instance_id
        WHERE r.ref = ? AND i.surface IS NOT NULL
        ORDER BY r.last_seen_at DESC
        """,
        (ref,),
    ):
        if row["conversation_id"] and is_conversation_locked(conn, config, str(row["conversation_id"])):
            continue
        display, lead_surface = find_lead_of_ended(conn, row["surface"], row["conversation_id"])
        if lead_surface is None:
            continue
        owner = map_lead_to_owner(conn, config, lead_surface, display)
        if owner is not None:
            return owner
    return None


def _map_session_to_owner(conn: sqlite3.Connection, row: sqlite3.Row, via: str) -> Owner:
    display = find_lead_of(conn, row["surface"])[0]
    return Owner(str(row["handle"]), str(row["conversation_id"]), row["surface"], display, via)


def find_last_pusher(conn: sqlite3.Connection, config: Config, repo: str, head: str) -> Owner | None:
    """The session that last committed or pushed to the PR's branch while it is live, its lead once it has ended. Only
    the latest writer in the PR's repo counts: an earlier one may have handed the branch on, so when the latest maps
    to no one the caller falls back to the PR's owner."""
    rows = conn.execute(
        """
        SELECT i.conversation_id, i.surface, coalesce(nullif(w.repo, ''), i.repo) AS repo, i.ended_at, s.handle
        FROM review_branch_writes w
        JOIN instances i ON i.instance_id = (
            SELECT instance_id FROM instances WHERE conversation_id = w.conversation_id
            ORDER BY last_observed_at DESC LIMIT 1
        )
        LEFT JOIN surfaces s ON s.surface = i.surface
        WHERE w.branch = ? ORDER BY w.at DESC
        """,
        (head,),
    ).fetchall()
    row = next((r for r in rows if r["repo"] is None or _is_writer_in_repo(config, r["repo"], repo)), None)
    if row is None:
        return None
    if is_conversation_locked(conn, config, str(row["conversation_id"])):
        return None
    if row["ended_at"] is None:
        if not row["handle"] or row["handle"] == config.assistant_handle:
            return None
        display = find_lead_of(conn, row["surface"])[0]
        return Owner(str(row["handle"]), str(row["conversation_id"]), row["surface"], display, "pushed")
    display, lead_surface = find_lead_of_ended(conn, row["surface"], str(row["conversation_id"]))
    return map_lead_to_owner(conn, config, lead_surface, display) if lead_surface else None


def _find_lead_of_ended_writer(
    conn: sqlite3.Connection, config: Config, ref: str, repo: str, head: str, wrote: bool
) -> Owner | None:
    """By its lead, an ended session that wrote to the PR's branch; else (not wrote) one that sat on the branch and
    named the PR, which is less: a reviewer does that too."""
    query = (
        """
        SELECT i.conversation_id, i.surface, coalesce(nullif(w.repo, ''), i.repo) AS repo FROM review_branch_writes w
        JOIN instances i ON i.conversation_id = w.conversation_id
        WHERE w.branch = ?1 AND i.ended_at IS NOT NULL AND i.surface IS NOT NULL
        ORDER BY w.at DESC, coalesce(i.last_activity_at, i.last_observed_at, 0) DESC
        """
        if wrote
        else """
        SELECT i.conversation_id, i.surface, i.repo FROM refs r
        JOIN instances i ON i.conversation_id = r.conversation_id
        WHERE r.ref = ?2 AND i.branch = ?1 AND i.ended_at IS NOT NULL AND i.surface IS NOT NULL
        ORDER BY coalesce(i.last_activity_at, i.last_observed_at, 0) DESC
        """
    )
    for row in conn.execute(query, (head,) if wrote else (head, ref)):
        if row["repo"] is not None and not _is_writer_in_repo(config, row["repo"], repo):
            continue
        if is_conversation_locked(conn, config, str(row["conversation_id"])):
            continue
        display, lead_surface = find_lead_of_ended(conn, row["surface"], str(row["conversation_id"]))
        owner = map_lead_to_owner(conn, config, lead_surface, display) if lead_surface else None
        if owner is not None:
            return owner
    return None


def _is_writer_in_repo(config: Config, writer_repo: str | None, repo: str) -> bool:
    """A host push names its repo in lower case, so the alias lookup ignores case too."""
    if not writer_repo:
        return False
    aliases = {k.lower(): v for k, v in config.pr_repo_aliases.items()}
    return aliases.get(writer_repo.lower(), writer_repo).lower() == repo.lower()


def find_owner_of_ref(
    conn: sqlite3.Connection, config: Config, ref: str, github_head: str, owned_only: bool = False
) -> Owner | None:
    """find_owner for a PR known by its ref alone: the queue's row names its repo and branch, else GitHub's head."""
    row = conn.execute("SELECT ref, repo, head FROM review_prs WHERE lower(ref) = lower(?)", (ref,)).fetchone()
    if row is not None:
        return find_owner(conn, config, str(row["ref"]), str(row["repo"]), str(row["head"]), owned_only)
    return find_owner(conn, config, ref, ref.removeprefix("pr:").partition("#")[0], github_head, owned_only)


def find_lead_of_ended(
    conn: sqlite3.Connection, surface: str | None, conversation_id: str | None
) -> tuple[str | None, str | None]:
    """As find_lead_of; a closed worker's tab and its parent link are gone, but its close recorded the lead."""
    display, lead_surface = find_lead_of(conn, surface)
    if lead_surface is not None or conversation_id is None:
        return display, lead_surface
    row = conn.execute(
        """
        SELECT l.display_name, l.surface FROM closed_workers c JOIN leads l ON l.name = c.parent_lead
        WHERE c.conversation_id = ? AND l.retired_at IS NULL ORDER BY c.closed_at DESC LIMIT 1
        """,
        (conversation_id,),
    ).fetchone()
    return (str(row["display_name"]), row["surface"]) if row is not None else (None, None)


def find_issue_lead(
    conn: sqlite3.Connection,
    config: Config,
    issue_ref: str,
    linked: list[str],
    closing: list[str],
    enrichment: Mapping[str, Mapping[str, object]],
) -> Owner | None:
    """The lead an issue's notices go to: the lead above the live session holding the issue's claim; a lead whose
    declared work names the issue or one of its linked PRs, or when the issue's project is in a lead's domains the one
    lead whose work names the issue itself; else that domain's lead, or no one while it is not live. Without such a
    lead, in a PR's owner order: the lead above a live session on a branch named after the issue, else above the owner
    of a closing PR; the lead of an ended session on such a branch; a lead whose scope names the issue. Only a lead can
    act on an issue, so a worker hands it up. Naming an issue in a prompt or a message makes no one its owner. None
    when no live lead is found."""
    key = issue_ref.removeprefix("issue:")
    wanted = {r.lower() for r in (issue_ref, *linked)}
    leads = list_leads(conn)

    def lead_above(surface: str | None, conversation_id: str | None = None) -> Owner | None:
        display, lead_surface = find_lead_of_ended(conn, surface, conversation_id)
        return map_lead_to_owner(conn, config, lead_surface, display) if lead_surface else None

    claimed = _find_owner_from_claim(conn, config, issue_ref)
    if claimed is not None and (owner := lead_above(claimed[0]["surface"])) is not None:
        return owner
    by_name = {lead.name: lead for lead in leads}
    domain = find_domain_owner(conn, key)
    # Over a domain only the issue itself counts: taking it is what tells the domain's lead, and a PR list can miss one.
    declares = wanted if domain is None else {issue_ref.lower()}
    named = list(
        dict.fromkeys(
            by_name[str(chunk["lead"])]
            for chunk in conn.execute("SELECT lead, refs FROM lead_work WHERE done_at IS NULL ORDER BY updated_at DESC")
            if str(chunk["lead"]) in by_name and declares & {str(r).lower() for r in json.loads(str(chunk["refs"]))}
        )
    )
    for lead in named if domain is None or len(named) == 1 else []:
        owner = map_lead_to_owner(conn, config, lead.surface, lead.display_name)
        if owner is not None:
            return owner
    if domain is not None:
        return map_lead_to_owner(conn, config, domain.lead.surface, domain.lead.display_name)
    on_branch = _list_sessions_on_issue_branch(conn, key)
    for row in on_branch:
        if (
            row["ended_at"] is None
            and _may_own(conn, config, row)
            and (owner := lead_above(row["surface"])) is not None
        ):
            return owner
    for ref in closing:
        head = str((enrichment.get(ref) or {}).get("head") or "")
        found = find_owner_of_ref(conn, config, ref, head, owned_only=True)
        owner = lead_above(found.surface) if found else None
        if owner is not None:
            return owner
    for row in on_branch:
        if row["ended_at"] is None or is_conversation_locked(conn, config, str(row["conversation_id"])):
            continue
        if (owner := lead_above(row["surface"], str(row["conversation_id"]))) is not None:
            return owner
    for lead in leads:
        if key.upper() in _ISSUE_KEY_RE.findall(f"{lead.scope} {lead.linear_refs}".upper()):
            owner = map_lead_to_owner(conn, config, lead.surface, lead.display_name)
            if owner is not None:
                return owner
    return None


def _list_sessions_on_issue_branch(conn: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
    """Sessions whose branch names the whole issue key (PROJ-1 is not PROJ-10), live first, the latest active first."""
    pattern = re.compile(rf"(?<![a-z0-9]){re.escape(key.lower())}(?![0-9])")
    rows = conn.execute(
        """
        SELECT i.conversation_id, i.surface, i.branch, i.ended_at, s.handle FROM instances i
        LEFT JOIN surfaces s ON s.surface = i.surface
        WHERE instr(lower(i.branch), ?) > 0 AND i.surface IS NOT NULL AND i.conversation_id IS NOT NULL
        ORDER BY i.ended_at IS NOT NULL, coalesce(i.last_activity_at, i.last_observed_at, 0) DESC
        """,
        (key.lower(),),
    )
    return [r for r in rows if pattern.search(str(r["branch"]).lower())]


def _may_own(conn: sqlite3.Connection, config: Config, row: sqlite3.Row) -> bool:
    return row["handle"] != config.assistant_handle and not is_conversation_locked(
        conn, config, str(row["conversation_id"])
    )


def _find_owner_from_claim(conn: sqlite3.Connection, config: Config, ref: str) -> tuple[sqlite3.Row, str] | None:
    """A live session holding the PR's claim is working on it right now, whatever the branch name says."""
    for row in conn.execute(
        """
        SELECT i.conversation_id, i.surface, s.handle FROM claims c
        JOIN instances i ON i.conversation_id = c.holder_conversation AND i.ended_at IS NULL
        JOIN surfaces s ON s.surface = i.surface
        WHERE lower(c.resource) = lower(?) AND s.handle IS NOT NULL
        ORDER BY c.renewed_at DESC
        """,
        (ref,),
    ):
        if _may_own(conn, config, row):
            return row, "claim"
    return None


def _find_lead_over_side_task(
    conn: sqlite3.Connection, config: Config, holder: sqlite3.Row, repo: str, head: str
) -> Owner | None:
    """The live lead above a worker that holds the PR's claim but never wrote to its branch: such a claim is for a
    side task (a sandbox, a dry run), and the PR's notices must reach someone who acts on them."""
    display, lead_surface = find_lead_of(conn, holder["surface"])
    if lead_surface is None or lead_surface == holder["surface"]:
        return None
    writes = conn.execute(
        """
        SELECT coalesce(nullif(w.repo, ''), i.repo) AS repo FROM review_branch_writes w
        LEFT JOIN instances i ON i.conversation_id = w.conversation_id
        WHERE w.conversation_id = ? AND w.branch = ?
        """,
        (holder["conversation_id"], head),
    )
    if any(_is_writer_in_repo(config, row["repo"], repo) for row in writes):
        return None
    return map_lead_to_owner(conn, config, lead_surface, display)


def _find_lead_from_work(conn: sqlite3.Connection, config: Config, ref: str, head: str, by_issue: bool) -> Owner | None:
    """The lead whose live work names the PR; by_issue, the one lead whose work, else the one whose scope, names an
    issue its title or branch names."""
    row = conn.execute("SELECT title FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    keys = set(_ISSUE_KEY_RE.findall(f"{row['title'] if row else ''} {head}".upper())) if by_issue else set[str]()
    wanted = {f"issue:{key}" for key in keys} if by_issue else {ref}
    # Of two leads whose work names the same PR, the one that declared it last is the one on it now.
    named: dict[str, int] = {}
    for chunk in conn.execute("SELECT lead, refs, updated_at FROM lead_work WHERE done_at IS NULL"):
        if wanted & {str(r) for r in json.loads(str(chunk["refs"]))}:
            lead_name, updated = str(chunk["lead"]), int(chunk["updated_at"] or 0)
            named[lead_name] = max(named.get(lead_name, 0), updated)
    leads = list_leads(conn)
    matches = [sorted((lead for lead in leads if lead.name in named), key=lambda lead: -named[lead.name])]
    if by_issue:
        matches.append(
            [lead for lead in leads if keys & set(_ISSUE_KEY_RE.findall(f"{lead.scope} {lead.linear_refs}".upper()))]
        )
        # An issue several leads name is an umbrella, or one a lead did a part of: any pick could be wrong.
        matches = [found for found in matches if len(found) == 1]
    for found in matches:
        for lead in found:
            owner = map_lead_to_owner(conn, config, lead.surface, lead.display_name)
            if owner is not None:
                return owner
    return None


def find_lead_above(conn: sqlite3.Connection, config: Config, owner: Owner) -> Owner | None:
    """The live lead above a worker that owns a PR; None when the owner is a lead itself or has none."""
    if owner.via == "lead":
        return None
    display, surface = find_lead_of(conn, owner.surface)
    if surface is None or surface == owner.surface:
        return None
    return map_lead_to_owner(conn, config, surface, display)


def map_lead_to_owner(
    conn: sqlite3.Connection, config: Config, surface: str | None, display: str | None
) -> Owner | None:
    live = conn.execute(
        """
        SELECT i.conversation_id, s.handle FROM instances i JOIN surfaces s ON s.surface = i.surface
        WHERE i.surface = ? AND i.ended_at IS NULL AND i.conversation_id IS NOT NULL AND s.handle IS NOT NULL
        ORDER BY i.proc_start_ms DESC LIMIT 1
        """,
        (surface,),
    ).fetchone()
    if live is None or live["handle"] == config.assistant_handle:
        return None
    if is_conversation_locked(conn, config, str(live["conversation_id"])):
        return None
    return Owner(str(live["handle"]), str(live["conversation_id"]), surface, display, "lead")
