import json
import re
import sqlite3
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import TypedDict, cast
from urllib.parse import urlsplit

from bridge.activity import RunningShell, SessionActivity
from bridge.asks import is_verification_locked
from bridge.board import (
    ACK_POST,
    SYSTEM_CONVERSATION,
    AddressError,
    Party,
    Recipient,
    convert_item_id_to_answer_ref,
    convert_item_id_to_question_ref,
    resolve_handle,
    send_message,
)
from bridge.claims import list_claims, load_hotspots
from bridge.colleague_comments import POSTING, load_draft_entry, map_db_to_colleague_feed
from bridge.compaction import read_context_death
from bridge.config import Config
from bridge.enrich import is_ref_ended, load_enrichment
from bridge.errlog import log_error
from bridge.feed import (
    ANSWER_KINDS,
    DELIVERY_MARKS,
    OPEN_KINDS,
    PICK_LABEL,
    RELAYED_ANSWER,
    USER_CONVERSATION,
    WITHDRAWN,
    convert_owner_message_to_own_words,
    find_assistant_undelivered_notices,
    resolve_tab,
)
from bridge.host_workers import HOST_KIND_PREFIX
from bridge.leads import (
    TINTS,
    Lead,
    find_lead_of,
    find_lead_on_surface,
    is_conversation_locked,
    list_lead_work,
    list_leads,
)
from bridge.pages import find_bare_page_refs, list_pages, map_url_to_page_slug
from bridge.refs import find_ref_spans, map_ref_to_label
from bridge.registry import find_lead_tab_title, list_sessions
from bridge.remote import REMOTE_STALE_AFTER_MS
from bridge.review_github import CI_BLOCKED_BY_BILLING
from bridge.signals import CI_STOPPED, STALL, map_enrichment_to_status
from bridge.status_watchers import find_owner_needs
from bridge.watcher import BLOCKED_AFTER_S
from bridge.workers import WORKER_CAP

ROOM_POSTS = 80
CLAIM_LINES_FOR_MS = 24 * 3_600_000
STALE_QUESTION_MS = 3 * 24 * 3_600_000
ANSWERS_MAX = 100
WORKER_GONE_AFTER_MS = 2 * 3_600_000
TABS_STALE_MS = 45_000
ACTIVITY_STALE_MS = 45_000
SILENT_TURN_MS = 30 * 60_000
REMOTE_LINK_MS = 7 * 24 * 3_600_000
# The command that starts a run is logged just before it starts, and the two hosts' clocks differ a little.
REMOTE_LINK_BEFORE_START_MS = 10 * 60_000
RED_CI_ESCALATE_MS = 2 * 3_600_000
BILLING_KEY = "billing:"
_BILLING_PRS_NAMED_MAX = 20
WORKER_HOLDS_KINDS = ("pr", "gh-issue", "issue")
_MESSAGE_POST_TYPES = (None, "report", "question", "handoff")
_SIGNATURE_RE = re.compile(r"\s*([^:()\n]{1,60}?)\s*(?:\(([^:()\n]{1,60})\))?\s*:\s*")
# A worker's tab keeps the brief's first words until its lead names it; those say nothing about the task.
_UNNAMED_TASK_RE = re.compile(r"worker brief|your brief", re.I)
_HOST_STATUS_TO_TAB = {"active": "active", "idle": "completed"}
NOTHING_FOR_ME = "nothing for me"
NOW, DECIDE, CORRECTION, RESULT, FYI = "now", "decide", "correction", "result", "fyi"
"""The message types the dashboard shows, by what the owner has to do: act now, answer, re-read, read, nothing."""
_SECTION_LABELS = rf"What|Why now|{PICK_LABEL}|Cost|Cost of [\w' -]{{1,40}}|[A-Z][\w'-]*(?: [\w'-]+){{0,2}} cost"
_ROLLUP_ORDER = ("stuck", "working", "waiting", "unknown", "rest")


@dataclass(frozen=True)
class Evidence:
    """Everything known about one session; None means that source has nothing to say, not that the answer is no."""

    tab_status: str | None
    tab_fresh: bool
    blocked_for_ms: int | None
    activity: SessionActivity | None
    silent_for_ms: int | None
    remote_running: tuple[str, ...]
    remote_unsure: tuple[str, ...]
    waits: tuple[str, ...]
    context_dead: str | None = None
    """Why its tab can take no turn, if so."""
    hook_status: str | None = None
    """active or idle, as the hooks of an agent that writes no session file (Codex) last said; None for Claude."""


def map_db_to_guild(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    url_of: Callable[[str], str],
    tree: dict[str, object] | None = None,
    tree_at: int | None = None,
    activity: dict[int, SessionActivity] | None = None,
    activity_at: int | None = None,
) -> dict[str, object]:
    sessions = list_sessions(conn, now)
    tabs = _map_tree_to_tabs(tree, config)
    tabs_fresh = tree is not None and (tree_at is None or now - tree_at <= TABS_STALE_MS)
    activity_fresh = activity is not None and (activity_at is None or now - activity_at <= ACTIVITY_STALE_MS)
    by_surface = {s.surface: s for s in sessions}
    focus_of = {s.conversation_id: s.focus for s in sessions if s.conversation_id}
    holds_of: dict[str, list[dict[str, object]]] = {}
    for conversation_id, claim in _load_active_claims_by_holder(conn, config, now, url_of):
        if claim["kind"] in WORKER_HOLDS_KINDS:
            holds_of.setdefault(conversation_id, []).append(
                {"ref": claim["resource"], "label": claim["label"], "url": claim["url"]}
            )
    enrichment = load_enrichment(conn, now)
    leads: list[dict[str, object]] = []
    needs: list[dict[str, object]] = _map_open_posts_to_needs(conn, config, now, url_of)
    authors: dict[str, str] = {}
    worker_tasks: dict[str, str] = {}
    active = list_leads(conn)
    for lead in active:
        if lead.surface and config.hides(*_tab_names(conn, lead.surface)):
            continue
        session = by_surface.get(lead.surface)
        conversation = session.conversation_id if session else None
        if conversation:
            authors[conversation] = lead.name
        tab_id = _agterm_session_of(conn, lead.surface)
        chunks = list_lead_work(conn, lead.name)
        chunk_refs = [ref for chunk in chunks for ref in chunk.refs]

        def evidence_for(pid: int | None, conversation_id: str | None, tab: dict[str, object] | None, refs: list[str]):
            return _gather_evidence(
                conn, config, now, tab, tabs_fresh, pid, conversation_id, activity if activity_fresh else None,
                enrichment, refs,
            )  # fmt: skip

        lead_tab = next((t for t in tabs if t.get("id") == tab_id), None)
        own: dict[str, object] = map_evidence_to_state(
            evidence_for(session.pid if session else None, conversation, lead_tab, chunk_refs)
        )
        workers: list[dict[str, object]] = []
        # The cap counts every nested tab, as `guild worker` does; the dots leave out the long idle ones.
        worker_count = sum(1 for tab in tabs if tab_id and tab.get("parent") == tab_id)
        for tab in tabs:
            if not tab_id or tab.get("parent") != tab_id:
                continue
            instance = _load_tab_instance(conn, str(tab.get("id")))
            host = _map_instance_to_host(instance)
            if host and instance is not None:
                tab = _map_host_instance_to_tab(tab, instance)
            worker_conversation = str(instance["conversation_id"]) if instance and instance["conversation_id"] else None
            if worker_conversation:
                authors[worker_conversation] = lead.name
                worker_tasks[worker_conversation] = str(tab.get("name") or "")
            if host:
                # Its pid here is the tab's ssh loop, whose CPU and files say nothing about the worker.
                state = map_host_worker_to_state(tab, host, evidence_for(None, worker_conversation, tab, []), now)
            else:
                state = map_evidence_to_state(
                    evidence_for(int(instance["pid"]) if instance else None, worker_conversation, tab, [])
                )
            if tabs_fresh and _worker_is_gone(str(state["state"]), tab, instance is not None, now):
                continue
            surface = instance["surface"] if instance else None
            workers.append(
                {
                    "task": tab.get("name"),
                    "surface": surface,
                    "host": host,
                    "focus": focus_of.get(worker_conversation) if worker_conversation else None,
                    "holds": holds_of.get(worker_conversation, []) if worker_conversation else [],
                    **state,
                }
            )
        if session is None or session.status in ("offline", "ended"):
            own = {"state": "stuck", "why": "no live session"}
            seen_at = session.last_activity_at or session.last_observed_at if session else None
            needs.append(
                {
                    "type": "lead-down",
                    "dismiss_key": f"lead-down:{lead.name}:{_find_latest_instance_id(conn, lead.surface)}",
                    "lead": lead.display_name,
                    "surface": lead.surface,
                    "text": f"{lead.display_name} has no live session",
                    **({"at": seen_at} if seen_at else {}),
                }
            )
        leads.append(
            {
                "name": lead.name,
                "display_name": lead.display_name,
                "tab_name": find_lead_tab_title(conn, lead.name),
                "tint": _find_tint_of_lead(lead, tree, tab_id),
                "surface": lead.surface,
                **map_states_to_rollup(own, workers),
                "focus": None if session is None or session.status in ("offline", "ended") else session.focus,
                "holds": holds_of.get(conversation, []) if conversation else [],
                "workers": workers,
                "worker_count": worker_count,
                "worker_cap": WORKER_CAP,
                "asks_you": _has_open_post(conn, conversation, now),
                "work": [
                    {
                        "lead": lead.name,
                        "name": c.name,
                        "about": c.about,
                        "links": [_map_ref_to_link(r, enrichment, url_of) for r in c.refs],
                        "set_at": c.set_at,
                        "from_queue": False,
                    }
                    for c in chunks
                ],
            }
        )
    needs.extend(_load_undelivered_to_needs(conn, config))
    needs.extend(_load_assistant_undelivered_to_needs(conn, config))
    needs.extend(
        {**need, "dismiss_key": f"watcher:{need['path']}\n{need['text']}"}
        for need in find_owner_needs(config.watchers, now)
    )
    dismissed = {str(r[0]) for r in conn.execute("SELECT key FROM dismissed_needs")}
    needs = [need for need in needs if need.get("dismiss_key") not in dismissed]
    needs = [{**need, "message_type": NOW if _is_now(need) else DECIDE} for need in needs]
    needs.sort(key=lambda need: need["message_type"] != NOW)
    answers = _load_answers(conn, config, url_of)
    # An opened correction loses its place on top, so the cut must not drop it while the owner reads it.
    shown_answers = [a for i, a in enumerate(answers) if i < ANSWERS_MAX or a["message_type"] == CORRECTION]
    return {
        "now": now,
        "tabs_at": tree_at,
        "activity_at": activity_at if activity_fresh else None,
        "user": config.user_alias or "user",
        "review_bot": config.review_bot_name,
        "needs": needs,
        "answers": shown_answers,
        "answers_more": len(answers) - len(shown_answers),
        "leads": leads,
        "room": _load_room(conn, config, now, url_of, active, authors, worker_tasks),
        "colleague_comments": map_db_to_colleague_feed(conn, config, now),
        "claims": _load_active_claims(conn, config, now, url_of),
        "hotspots": _load_hotspots(conn, config, now, url_of),
    }


def _is_now(need: dict[str, object]) -> bool:
    """An urgent question still waiting for the owner, or a lead with no live session; an answer on its way is not."""
    return (bool(need.get("urgent")) and not need.get("delivering")) or need["type"] == "lead-down"


def map_evidence_to_state(evidence: Evidence) -> dict[str, object]:
    """Claude's session file and process tree beat agterm's status, which a crash or an Esc can leave behind."""
    if evidence.context_dead:
        return {"state": "stuck", "why": evidence.context_dead}
    if evidence.tab_fresh and evidence.tab_status == "blocked":
        blocked = evidence.blocked_for_ms
        if blocked is not None and blocked >= BLOCKED_AFTER_S * 1000:
            return {"state": "stuck", "why": f"a dialog has been open in its tab for {_convert_ms_to_age(blocked)}"}
        return {"state": "waiting", "why": "waiting on a dialog in its tab"}
    activity = evidence.activity
    if activity is not None:
        if activity.file_status == "busy":
            if activity.shells:
                return {"state": "working", "why": _describe_shell(activity.shells)}
            if evidence.silent_for_ms is not None and evidence.silent_for_ms > SILENT_TURN_MS:
                silence = _convert_ms_to_age(evidence.silent_for_ms)
                return {"state": "unknown", "why": f"says it is busy, but wrote nothing for {silence}"}
            return {"state": "working", "why": "in a turn"}
        if activity.shells:
            return {"state": "working", "why": _describe_shell(activity.shells)}
        if activity.file_status == "shell":
            return {"state": "working", "why": "a shell is running"}
    if evidence.remote_running:
        return {"state": "working", "why": "running on " + evidence.remote_running[0]}
    if evidence.remote_unsure:
        return {"state": "unknown", "why": f"cannot tell whether {evidence.remote_unsure[0]} is running"}
    if activity is None:
        if not evidence.tab_fresh:
            return {"state": "unknown", "why": "agterm is not answering"}
        if evidence.tab_status in ("active", "completed"):
            return {"state": "unknown", "why": "no process found for this tab"}
        return {"state": "rest", "why": "no agent in this tab"}
    if evidence.waits:
        return {"state": "waiting", "why": evidence.waits[0]}
    if activity.file_status == "idle":
        return {"state": "rest", "why": "turn ended, nothing running"}
    if evidence.hook_status == "active":
        return {"state": "working", "why": "in a turn"}
    if evidence.hook_status == "idle":
        return {"state": "rest", "why": "turn ended"}
    return {"state": "unknown", "why": "no session file for this process"}


def map_host_worker_to_state(tab: dict[str, object], host: str, evidence: Evidence, now: int) -> dict[str, object]:
    status = tab.get("status")
    changed = tab.get("statusChangedAt")
    since_ms = now - int(changed * 1000) if isinstance(changed, int | float) else None
    if evidence.context_dead:
        return {"state": "stuck", "why": f"{evidence.context_dead} on {host}"}
    if status == "blocked":
        if since_ms is not None and since_ms >= BLOCKED_AFTER_S * 1000:
            return {"state": "stuck", "why": f"a dialog has been open on {host} for {_convert_ms_to_age(since_ms)}"}
        return {"state": "waiting", "why": f"waiting on a dialog on {host}"}
    if status == "active":
        return {"state": "working", "why": f"in a turn on {host}"}
    if evidence.waits:
        return {"state": "waiting", "why": evidence.waits[0]}
    return {"state": "rest", "why": f"turn ended on {host}"}


def map_states_to_rollup(own: dict[str, object], workers: list[dict[str, object]]) -> dict[str, object]:
    """A lead whose turn ended with workers running is working: the row must say what its team is doing."""
    states = [str(own["state"]), *[str(w["state"]) for w in workers]]
    top = next(state for state in _ROLLUP_ORDER if state in states)
    if top == own["state"]:
        return dict(own)
    matching = [w for w in workers if w["state"] == top]
    if top == "waiting":
        return {"state": top, "why": matching[0]["why"]}
    names = ", ".join(str(w["task"]) for w in matching[:2]) + (f" +{len(matching) - 2}" if len(matching) > 2 else "")
    return {"state": top, "why": f"{names}: {matching[0]['why']}"}


def _gather_evidence(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    tab: dict[str, object] | None,
    tabs_fresh: bool,
    pid: int | None,
    conversation_id: str | None,
    activity: dict[int, SessionActivity] | None,
    enrichment: dict[str, dict[str, object]],
    extra_refs: list[str],
) -> Evidence:
    status = tab.get("status") if tab else None
    blocked_for: int | None = None
    if status == "blocked" and tab:
        notice = conn.execute(
            "SELECT first_seen_at FROM blocked_notices WHERE agterm_session = ?", (str(tab.get("id")),)
        ).fetchone()
        blocked_for = now - int(notice[0]) if notice else None
    session_activity = activity.get(pid) if activity is not None and pid is not None else None
    last_write = session_activity.last_write_ms if session_activity else None
    running, unsure = _load_remote_work(conn, config, conversation_id, now)
    hook = (
        conn.execute(
            "SELECT status FROM instances WHERE pid = ? AND agent != 'claude' AND ended_at IS NULL"
            " ORDER BY last_observed_at DESC LIMIT 1",
            (pid,),
        ).fetchone()
        if pid is not None
        else None
    )
    return Evidence(
        tab_status=str(status) if status else None,
        tab_fresh=tabs_fresh,
        blocked_for_ms=blocked_for,
        activity=session_activity,
        silent_for_ms=now - last_write if last_write else None,
        remote_running=running,
        remote_unsure=unsure,
        waits=tuple(_load_waits(conn, config, conversation_id, now, enrichment, extra_refs)),
        context_dead=read_context_death(conn, conversation_id),
        hook_status=str(hook[0]) if hook else None,
    )


def _describe_shell(shells: tuple[RunningShell, ...]) -> str:
    longest = max(shells, key=lambda shell: shell.for_ms)
    more = f" (+{len(shells) - 1} more)" if len(shells) > 1 else ""
    return f"running {longest.label} for {_convert_ms_to_age(longest.for_ms)}{more}"


def _convert_ms_to_age(ms: int) -> str:
    minutes = max(0, ms // 60_000)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h" if minutes < 1440 else f"{minutes // 1440}d"


def _load_remote_work(
    conn: sqlite3.Connection, config: Config, conversation_id: str | None, now: int
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Remote tmux sessions this conversation drove (by name or id) whose agent works, or may: (running, unsure).

    A link holds for days, since a run outlives the command that started it, but not for a later run under one name.
    """
    if conversation_id is None:
        return (), ()
    running: list[str] = []
    unsure: list[str] = []
    for link in conn.execute(
        """
        SELECT d.host, d.session, d.last_seen_at, h.ok_at FROM remote_drivers d
        LEFT JOIN remote_hosts h ON h.host = d.host
        WHERE d.conversation_id = ? AND d.last_seen_at > ?
        """,
        (conversation_id, now - REMOTE_LINK_MS),
    ):
        host, session = str(link["host"]), str(link["session"])
        fresh = link["ok_at"] is not None and now - int(link["ok_at"]) <= REMOTE_STALE_AFTER_MS
        earliest_start = int(link["last_seen_at"]) + REMOTE_LINK_BEFORE_START_MS
        for row in conn.execute(
            """
            SELECT json_extract(data, '$.tmux') AS tmux, json_extract(data, '$.started_at') AS started_at,
                   json_extract(data, '$.state') AS state
            FROM remote_sessions WHERE host = ?1
              AND (json_extract(data, '$.tmux') = ?2 OR json_extract(data, '$.tmux_id') = ?2)
            """,
            (host, session),
        ):
            started = row["started_at"]
            if config.hides(str(row["tmux"])) or (started is not None and int(started) > earliest_start):
                continue
            label = f"{host}/{row['tmux']}"
            if row["state"] == "unknown" or (row["state"] == "working" and not fresh):
                unsure.append(label)
            elif row["state"] == "working":
                running.append(label)
    return tuple(running), tuple(unsure)


def _worker_is_gone(state: str, tab: dict[str, object], has_process: bool, now: int) -> bool:
    """Stale means gone, but a live process whose state cannot be read stays: that is what unknown is for."""
    if state == "unknown" and has_process:
        return False
    changed = tab.get("statusChangedAt")
    if not isinstance(changed, int | float):
        return state == "rest"
    return state in ("rest", "unknown") and now - changed * 1000 > WORKER_GONE_AFTER_MS


def _agterm_session_of(conn: sqlite3.Connection, surface: str | None) -> str | None:
    row = conn.execute("SELECT agterm_session FROM surfaces WHERE surface = ?", (surface,)).fetchone()
    return str(row[0]) if row and row[0] else None


def _map_instance_to_host(instance: sqlite3.Row | None) -> str | None:
    kind = str(instance["kind"] or "") if instance is not None else ""
    return kind.removeprefix(HOST_KIND_PREFIX) if kind.startswith(HOST_KIND_PREFIX) else None


def _map_host_instance_to_tab(tab: dict[str, object], instance: sqlite3.Row) -> dict[str, object]:
    """agterm sees only ssh in a host worker's tab; the worker's own hooks give the status it would show."""
    status = "blocked" if instance["attention"] else _HOST_STATUS_TO_TAB.get(str(instance["status"]))
    changed = instance["attention_at"] or instance["last_activity_at"]
    return {**tab, "status": status, "statusChangedAt": int(changed) / 1000 if changed else tab.get("statusChangedAt")}


def _load_tab_instance(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT i.pid, i.conversation_id, i.surface, i.kind, i.status, i.attention, i.attention_at, i.last_activity_at
        FROM surfaces s
        JOIN instances i ON i.surface = s.surface AND i.ended_at IS NULL
        WHERE s.agterm_session = ? ORDER BY i.proc_start_ms DESC LIMIT 1
        """,
        (session_id,),
    ).fetchone()


def _map_tree_to_tabs(tree: dict[str, object] | None, config: Config) -> list[dict[str, object]]:
    tabs: list[dict[str, object]] = []
    workspaces = tree.get("workspaces") if tree else None
    for workspace in cast(list[dict[str, object]], workspaces if isinstance(workspaces, list) else []):
        sessions = workspace.get("sessions")
        for tab in cast(list[dict[str, object]], sessions if isinstance(sessions, list) else []):
            if not config.hides(str(tab.get("name")), str(workspace.get("name"))):
                tabs.append(tab)
    return tabs


def _load_waits(
    conn: sqlite3.Connection,
    config: Config,
    conversation_id: str | None,
    now: int,
    enrichment: dict[str, dict[str, object]],
    extra_refs: list[str],
) -> list[str]:
    """Named someones only, each backed by a row: an open post, an open request, or CI running on the session's PR."""
    waits: list[str] = []
    if conversation_id is not None:
        if _has_open_post(conn, conversation_id, now):
            waits.append("waiting for you")
        for row in conn.execute(
            """
            SELECT r.handle, r.conversation_id FROM messages m JOIN message_recipients r ON r.message_id = m.id
            WHERE m.from_conversation = ? AND m.kind = 'request' AND m.cancelled_at IS NULL AND m.created_at > ?
              AND r.acked_at IS NULL AND r.done_at IS NULL AND r.declined_at IS NULL
            """,
            (conversation_id, now - STALE_QUESTION_MS),
        ):
            if not is_conversation_locked(conn, config, str(row["conversation_id"])):
                waits.append(f"waiting on {row['handle']}")
    refs = list(extra_refs)
    if conversation_id is not None:
        refs += [
            str(r[0])
            for r in conn.execute(
                """
                SELECT ref FROM refs WHERE conversation_id = ?1 AND source = 'pr-link'
                UNION SELECT resource FROM claims WHERE holder_conversation = ?1
                """,
                (conversation_id,),
            )
        ]
    for ref in dict.fromkeys(refs):
        data = enrichment.get(ref)
        if (
            ref.startswith("pr:")
            and data
            and data.get("state") == "OPEN"
            and data.get("checks") in ("PENDING", "EXPECTED")
            and not data.get("stale")
        ):
            waits.append(f"waiting on CI, {map_ref_to_label(ref)}")
    return waits


def _has_open_post(conn: sqlite3.Connection, conversation_id: str | None, now: int) -> bool:
    if conversation_id is None:
        return False
    marks = ",".join("?" * len(OPEN_KINDS))
    row = conn.execute(
        f"""
        SELECT 1 FROM user_items WHERE from_conversation = ? AND resolved_at IS NULL AND source = 'agent'
          AND kind IN ({marks}) AND created_at > ? LIMIT 1
        """,
        (conversation_id, *OPEN_KINDS, now - STALE_QUESTION_MS),
    ).fetchone()
    return row is not None


def _map_ref_to_link(
    ref: str, enrichment: dict[str, dict[str, object]], url_of: Callable[[str], str]
) -> dict[str, object]:
    data = enrichment.get(ref)
    # A state past its refresh is left out: an old "CI running" on the page would be a guess.
    status = map_enrichment_to_status(ref, data) if data and "state" in data and not data.get("stale") else None
    finished = bool(data) and is_ref_ended(data)
    return {
        "kind": ref.partition(":")[0],
        "label": map_ref_to_label(ref),
        "url": url_of(ref),
        "state": status.label if status else None,
        "title": str(data.get("title") or "") if data else "",
        "finished": finished,
    }


def add_queue_prs_to_leads(
    conn: sqlite3.Connection, guild: dict[str, object], queue_prs: list[dict[str, object]]
) -> None:
    """A review queue PR that no open chunk on the page names is listed among its owning lead's work, marked
    from_queue, so the work matches the queue; derived on each read, never stored. One whose owner is no lead on the
    page goes to queue_prs_without_lead. set_at is when the queue first saw it."""
    leads = cast(list[dict[str, object]], guild["leads"])
    shown = [str(lead["name"]) for lead in leads]
    named = {
        str(ref).lower()
        for (refs,) in conn.execute(
            f"SELECT refs FROM lead_work WHERE done_at IS NULL AND lead IN ({','.join('?' * len(shown))})", shown
        )
        for ref in cast(list[object], json.loads(str(refs)))
    }
    by_name = {str(lead["display_name"]).lower(): lead for lead in leads} | {
        str(lead["name"]).lower(): lead for lead in leads
    }
    without_lead: list[dict[str, object]] = []
    for pr in queue_prs:
        if str(pr["ref"]).lower() in named:
            continue
        link = {"kind": "pr", "label": pr["label"], "url": pr["url"], "state": None, "title": pr["title"],
                "finished": False}  # fmt: skip
        lead = by_name.get(str(pr.get("lead") or "").lower())
        if lead is None:
            without_lead.append(link)
            continue
        cast(list[dict[str, object]], lead["work"]).append(
            {
                "lead": lead["name"],
                "name": pr["title"],
                "about": None,
                "links": [link],
                "set_at": pr["first_seen_at"],
                "from_queue": True,
            }
        )
    guild["queue_prs_without_lead"] = without_lead


def post_signals_to_leads(
    conn: sqlite3.Connection, config: Config, signals: list[dict[str, object]], now: int
) -> list[Recipient]:
    """Each signal once, by its key, which stays the same while the underlying state does; a stalled review bot also
    once to the assistant, and red CI on a PR in the owner's queue once more to the assistant when it is still red
    two hours after its lead was told. One that fails is logged and undone alone, so it never holds back the rest."""
    signals = _drop_billing_stops_that_ended(conn, signals)
    posted = _forget_billing_stops_that_ended(conn, config, signals, now)
    billed = _list_billing_stops_by_org(signals)
    for signal in signals:
        conn.execute("SAVEPOINT signal_post")
        try:
            recipients = [_post_signal_to_lead(conn, config, signal, billed, now)]
            if signal.get("kind") == STALL:
                recipients.append(_post_signal_to_assistant(conn, config, signal, now))
            elif (org := _find_billing_org(signal)) is not None:
                org_signal = _map_signal_to_org_billing(signal, org, billed[org])
                recipients.append(_post_signal_to_assistant(conn, config, org_signal, now))
            elif is_red_ci_still_unfixed(conn, signal, now):
                hours = RED_CI_ESCALATE_MS // 3_600_000
                late = {**signal, "text": f"{signal['text']}: CI still red {hours} h after its lead was told"}
                recipients.append(_post_signal_to_assistant(conn, config, late, now))
        except Exception:
            conn.execute("ROLLBACK TO signal_post")
            conn.execute("RELEASE signal_post")
            log_error("signal post", f"{signal.get('key')}\n{traceback.format_exc()}")
            continue
        conn.execute("RELEASE signal_post")
        posted += [r for r in recipients if r is not None]
    return posted


def _find_billing_org(signal: dict[str, object]) -> str | None:
    if signal.get("kind") != CI_STOPPED or CI_BLOCKED_BY_BILLING not in str(signal["text"]):
        return None
    return _find_org_of_ref(str(signal["key"]).partition(f":{CI_STOPPED}:")[0])


def _list_billing_stops_by_org(signals: list[dict[str, object]]) -> dict[str, list[str]]:
    stopped: dict[str, dict[str, str]] = {}
    for signal in signals:
        if (org := _find_billing_org(signal)) is not None:
            ref = str(signal["key"]).partition(f":{CI_STOPPED}:")[0]
            stopped.setdefault(org, {}).setdefault(ref.lower(), map_ref_to_label(ref))
    return {org: list(labels.values()) for org, labels in stopped.items()}


def _map_signal_to_org_billing(signal: dict[str, object], org: str, labels: list[str]) -> dict[str, object]:
    named = ", ".join(labels[:_BILLING_PRS_NAMED_MAX])
    if len(labels) > _BILLING_PRS_NAMED_MAX:
        named += f" and {len(labels) - _BILLING_PRS_NAMED_MAX} more"
    text = (
        f"GitHub Actions is blocked for {org}: {CI_BLOCKED_BY_BILLING}, not a code failure. Stopped now: {named}. "
        "No PR there is told of it again until Actions runs a job; you then hear that it is over."
    )
    return {**signal, "key": f"{BILLING_KEY}{org}", "text": text}


def _drop_billing_stops_that_ended(
    conn: sqlite3.Connection, signals: list[dict[str, object]]
) -> list[dict[str, object]]:
    """A PR's red CI keeps its billing reason after the account is paid up and nobody reruns it. An org's stop is live
    only while one of its blocked heads is newer than the newest head of the org that CI really ran on."""
    ran = _map_db_to_newest_ran_head_by_org(conn)

    def is_live(signal: dict[str, object], org: str) -> bool:
        ref, _, oid = str(signal["key"]).partition(f":{CI_STOPPED}:")
        row = conn.execute(
            "SELECT committed_at FROM review_heads WHERE lower(ref) = lower(?) AND oid = ?", (ref, oid)
        ).fetchone()
        return row is None or int(row["committed_at"]) > ran.get(org, 0)

    live = {org for s in signals if (org := _find_billing_org(s)) is not None and is_live(s, org)}
    return [s for s in signals if (org := _find_billing_org(s)) is None or org in live]


def _map_db_to_newest_ran_head_by_org(conn: sqlite3.Connection) -> dict[str, int]:
    ran: dict[str, int] = {}
    for row in conn.execute(
        """
        SELECT p.ref, h.committed_at FROM review_prs p JOIN review_heads h ON h.ref = p.ref AND h.oid = p.head_oid
        WHERE p.checks = 'SUCCESS' OR (p.checks = 'FAILURE' 
          AND p.ci_blocked_for = p.head_oid AND p.ci_blocked_by IS NULL)
        """
    ):
        org = _find_org_of_ref(str(row["ref"]))
        ran[org] = max(ran.get(org, 0), int(row["committed_at"]))
    return ran


def _find_org_of_ref(ref: str) -> str:
    return ref.partition(":")[2].partition("/")[0].lower()


def _forget_billing_stops_that_ended(
    conn: sqlite3.Connection, config: Config, signals: list[dict[str, object]], now: int
) -> list[Recipient]:
    """A billing stop is over once no PR of the org is stopped by it and CI ran on a head of the org committed after
    the stop was told: a stop signal also goes away while its PR is pushed or rerun into the same stop. Each handle
    told of the stop then hears that it is over, and a new stop is news again."""
    still = {org for s in signals if (org := _find_billing_org(s)) is not None}
    ran = _map_db_to_newest_ran_head_by_org(conn)
    told: list[Recipient] = []
    rows = conn.execute("SELECT key, posted_at FROM signal_posts WHERE key LIKE ?", (f"{BILLING_KEY}%",)).fetchall()
    for row in rows:
        key = str(row["key"])
        org, _, handle = key.removeprefix(BILLING_KEY).partition(":")
        if org in still or ran.get(org, 0) <= int(row["posted_at"]):
            continue
        conn.execute("SAVEPOINT billing_over")
        try:
            recipient = _tell_billing_over(conn, config, key, org, handle, now)
        except Exception:
            conn.execute("ROLLBACK TO billing_over")
            conn.execute("RELEASE billing_over")
            log_error("signal post", f"{key}\n{traceback.format_exc()}")
            continue
        conn.execute("RELEASE billing_over")
        if recipient is not None:
            told.append(recipient)
    return told


def _tell_billing_over(
    conn: sqlite3.Connection, config: Config, key: str, org: str, handle: str, now: int
) -> Recipient | None:
    """A handle with no live session or a locked conversation keeps its key, so it hears at a later poll."""
    try:
        recipient = resolve_handle(conn, handle)
    except AddressError:
        return None
    if is_conversation_locked(conn, config, recipient.conversation_id):
        return None
    text = f"GitHub Actions runs jobs again for {org}: the billing stop is over. Rerun the failed jobs it left."
    _send_report(conn, recipient, text, None, now)
    conn.execute("DELETE FROM signal_posts WHERE key = ?", (key,))
    return recipient


def is_red_ci_still_unfixed(conn: sqlite3.Connection, signal: dict[str, object], now: int) -> bool:
    """A draft's red CI is the author's own business, and a PR off the owner's queue is not waiting on anyone."""
    key = str(signal["key"])
    if signal.get("kind") != "ci" or signal.get("severity") == "info":
        return False
    told = conn.execute("SELECT posted_at FROM signal_posts WHERE lower(key) = lower(?)", (key,)).fetchone()
    if told is None or now - int(told["posted_at"]) < RED_CI_ESCALATE_MS:
        return False
    ref, head = key.rsplit(":ci:", 1)
    queued = conn.execute(
        """
        SELECT 1 FROM review_prs
        WHERE lower(ref) = lower(?) AND head_oid = ? AND closed_at IS NULL AND draft = 0
          AND checks IN ('FAILURE', 'ERROR')
        """,
        (ref, head),
    ).fetchone()
    return queued is not None


def _post_signal_to_lead(
    conn: sqlite3.Connection, config: Config, signal: dict[str, object], billed: dict[str, list[str]], now: int
) -> Recipient | None:
    key = str(signal["key"])
    surface = signal.get("surface")
    # A worker's tab is no lead's: its signal goes to the lead above it.
    lead = find_lead_on_surface(conn, find_lead_of(conn, surface if isinstance(surface, str) else None)[1])
    if lead is None or _is_signal_posted(conn, key):
        return None
    if (org := _find_billing_org(signal)) is not None:
        _forget_signal(conn, key.replace(f":{CI_STOPPED}:", ":ci:", 1))
        signal = _map_signal_to_org_billing(signal, org, billed[org])
        key = f"{signal['key']}:{lead.name}"
        if _is_signal_posted(conn, key):
            return None
    row = conn.execute(
        "SELECT conversation_id FROM instances WHERE surface = ? AND ended_at IS NULL "
        "AND conversation_id IS NOT NULL ORDER BY proc_start_ms DESC LIMIT 1",
        (lead.surface,),
    ).fetchone()
    if row is None or is_conversation_locked(conn, config, str(row[0])):
        return None
    return _send_signal(conn, signal, key, resolve_tab(conn, str(row[0]), lead.name), now)


def _post_signal_to_assistant(
    conn: sqlite3.Connection, config: Config, signal: dict[str, object], now: int
) -> Recipient | None:
    key = f"{signal['key']}:{config.assistant_handle}"
    if _is_signal_posted(conn, key):
        return None
    try:
        recipient = resolve_handle(conn, config.assistant_handle)
    except AddressError:
        return None
    if is_conversation_locked(conn, config, recipient.conversation_id):
        return None
    return _send_signal(conn, signal, key, recipient, now)


# A PR's ref comes spelled as each session wrote it (Acme/Web, acme/web); its signal is told once whatever the case.
def _is_signal_posted(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute("SELECT 1 FROM signal_posts WHERE lower(key) = lower(?)", (key,)).fetchone() is not None


def _forget_signal(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM signal_posts WHERE lower(key) = lower(?)", (key,))


def _send_signal(
    conn: sqlite3.Connection, signal: dict[str, object], key: str, recipient: Recipient, now: int
) -> Recipient:
    # A stall's or a CI stop's text says what it is; every other kind is named after its PR.
    text = str(signal["text"]) if signal.get("kind") in (STALL, CI_STOPPED) else f"{signal['text']} ({signal['kind']})"
    message_id = _send_report(conn, recipient, text, str(signal.get("url") or "") or None, now)
    conn.execute("INSERT INTO signal_posts (key, message_id, posted_at) VALUES (?, ?, ?)", (key, message_id, now))
    # A head can flip between a real failure and a GitHub stop as jobs are rerun; each flip is news again.
    kind = str(signal.get("kind"))
    other = {"ci": CI_STOPPED, CI_STOPPED: "ci"}.get(kind)
    if other and not key.startswith(BILLING_KEY):
        _forget_signal(conn, key.replace(f":{kind}:", f":{other}:", 1))
    return recipient


def _send_report(conn: sqlite3.Connection, recipient: Recipient, text: str, link: str | None, now: int) -> int:
    result = send_message(conn, Party(SYSTEM_CONVERSATION, "bridge"), [recipient], "info", text, now)
    # Not on the board: routine CI and review are for the lead, and the user must not see them.
    conn.execute("UPDATE messages SET post_type = 'report', link = ? WHERE id = ?", (link, result.message_id))
    return result.message_id


def _tab_names(conn: sqlite3.Connection, surface: str) -> tuple[str | None, str | None]:
    row = conn.execute("SELECT tab_name, workspace_name FROM surfaces WHERE surface = ?", (surface,)).fetchone()
    return (row["tab_name"], row["workspace_name"]) if row else (None, None)


def _find_tint_of_lead(lead: Lead, tree: dict[str, object] | None, tab_id: str | None) -> str | None:
    """As agterm shows it now; without its tree, the tint bridge asked for."""
    workspaces = tree.get("workspaces") if tree else None
    for workspace in cast(list[dict[str, object]], workspaces if isinstance(workspaces, list) else []):
        sessions = workspace.get("sessions")
        for tab in cast(list[dict[str, object]], sessions if isinstance(sessions, list) else []):
            if tab_id and tab.get("id") == tab_id:
                tint = tab.get("tint")
                return str(tint) if tint in TINTS else None
    return lead.tint


# From an opening ``` line to its closing line, or to the end when none closes it, as the page reads it.
_FENCED_CODE_RE = re.compile(r"(?ms)^[ \t]*(```+)[^`\n]*$.*?(?:^[ \t]*\1`*[ \t]*$|\Z)")


def map_body_to_sections(body: str, options: list[str]) -> list[dict[str, object]]:
    """A question's labels, each starting a section at a line start or after a sentence; an answer's name counts as a
    label. Anything else stays the author's text, line breaks included."""
    named = sorted((re.escape(option) for option in options if option), key=len, reverse=True)
    answers = "".join(f"|{option} cost|{option}" for option in named)
    fences = [match.span() for match in _FENCED_CODE_RE.finditer(body)]
    found = [
        match
        for match in re.finditer(rf"(?m)(?:^[ \t]*|(?<=[.!?])[ \t]+)({_SECTION_LABELS}{answers}):[ \t]*", body)
        if not any(start <= match.start() < end for start, end in fences)
    ]
    if not found:
        return [{"label": None, "text": body}]
    before = body[: found[0].start()].rstrip()
    sections: list[dict[str, object]] = [{"label": None, "text": before}] if before else []
    ends = [match.start() for match in found[1:]] + [len(body)]
    for match, end in zip(found, ends, strict=True):
        sections.append({"label": match.group(1), "text": body[match.end() : end].strip()})
    return sections


class CardFact(TypedDict):
    label: str
    text: str


class CardOption(TypedDict):
    label: str
    cost: str | None
    pick: bool


class DecisionCard(TypedDict):
    intro: str | None
    facts: list[CardFact]
    options: list[CardOption]
    pick_why: str | None


def map_sections_to_card(sections: list[dict[str, object]], options: list[str]) -> DecisionCard | None:
    """A question whose body has labelled sections, as a card: the facts, each answer with its cost, the recommended
    answer marked; None for a body with no labels, which the page shows as text."""
    if not any(section["label"] for section in sections):
        return None
    intro: list[str] = []
    facts: list[CardFact] = []
    costs: dict[str, str] = {}
    picked: str | None = None
    pick_why: str | None = None
    by_length = sorted(options, key=len, reverse=True)
    for section in sections:
        label, text = section["label"], str(section["text"])
        if not label:
            intro.append(text)
            continue
        named = next((o for o in options if label in (o, f"{o} cost")), None)
        if named is not None and named not in costs:
            costs[named] = text
            continue
        chosen = (
            next((o for o in by_length if re.match(rf"{re.escape(o)}(?!\w)", text)), None)
            if label == PICK_LABEL
            else None
        )
        if chosen is not None and picked is None:
            picked = chosen
            pick_why = text[len(chosen) :].lstrip(" .:;,\u2014\u2013-").strip() or None
            continue
        facts.append({"label": str(label), "text": text})
    return {
        "intro": "\n\n".join(intro) or None,
        "facts": facts,
        "options": [{"label": o, "cost": costs.get(o), "pick": o == picked} for o in options],
        "pick_why": pick_why,
    }


def _map_open_posts_to_needs(
    conn: sqlite3.Connection, config: Config, now: int, url_of: Callable[[str], str]
) -> list[dict[str, object]]:
    """A question leaves only when its answer has reached the session, or the owner dismisses it. A claim to type it
    counts as offered so a hook does not deliver it too, but it has not arrived until the typing is over."""
    marks = ",".join("?" * len(OPEN_KINDS))
    titles = {page.slug: page.title for page in list_pages(conn)}
    needs: list[dict[str, object]] = []
    for row in conn.execute(
        f"""
        SELECT id, created_at, from_conversation, from_handle, kind, text, body, links, options, urgent, answer,
               resolved_at, answer_message_id, command,
               (SELECT max(r.delivery_failed_at IS NOT NULL AND r.unproven_at IS NULL) FROM message_recipients r
                WHERE r.message_id = answer_message_id) AS delivery_failed,
               (SELECT r.handle FROM message_recipients r WHERE r.message_id = answer_message_id LIMIT 1) AS answer_to,
               (SELECT i.surface FROM message_recipients r JOIN instances i ON i.conversation_id = r.conversation_id
                WHERE r.message_id = answer_message_id AND i.ended_at IS NULL
                ORDER BY i.proc_start_ms DESC LIMIT 1) AS surface
        FROM user_items
        WHERE source = 'agent' AND kind IN ({marks})
          AND ((resolved_at IS NULL AND (created_at > ? OR id IN (SELECT item_id FROM colleague_calls)))
               OR (answer_message_id IS NOT NULL AND answer_dismissed_at IS NULL AND NOT EXISTS (
                   SELECT 1 FROM message_recipients r WHERE r.message_id = answer_message_id
                     AND (r.offered_at IS NOT NULL OR r.acked_at IS NOT NULL) AND r.typing_started_at IS NULL)))
        ORDER BY urgent DESC, kind = 'blocked' DESC, created_at
        """,
        (*OPEN_KINDS, now - STALE_QUESTION_MS),
    ):
        if is_conversation_locked(conn, config, str(row["from_conversation"])):
            continue
        options: list[str] = json.loads(row["options"]) if row["options"] else []
        sections = map_body_to_sections(str(row["body"]), options) if row["body"] else []
        delivering = row["answer_message_id"] is not None and row["resolved_at"] is not None
        colleague = load_draft_entry(conn, config, int(row["id"]))
        needs.append(
            {
                "type": "post",
                "id": row["id"],
                "question_ref": convert_item_id_to_question_ref(int(row["id"])),
                "at": row["created_at"],
                "kind": row["kind"],
                "from": row["from_handle"],
                "text": row["text"],
                "urgent": bool(row["urgent"]),
                "sections": sections,
                "card": map_sections_to_card(sections, options),
                "links": map_stored_links_to_card_links(row["links"], titles),
                "refs": find_text_links(config, url_of, titles, f"{row['text']}\n{row['body'] or ''}"),
                "options": options,
                "command": row["command"],
                **({"colleague": colleague} if colleague is not None else {}),
                # While its reply posts, the card offers no choice that would close it.
                **(
                    {"dismiss_key": f"colleague-posting:{row['id']}"}
                    if colleague is not None and colleague["status"] == POSTING
                    else {}
                ),
                **(
                    {
                        "delivering": True,
                        "answer": row["answer"],
                        "delivery_failed": bool(row["delivery_failed"]),
                        "answer_to": row["answer_to"],
                        "surface": row["surface"],
                    }
                    if delivering
                    else {}
                ),
            }
        )
    return needs


def _load_answers(conn: sqlite3.Connection, config: Config, url_of: Callable[[str], str]) -> list[dict[str, object]]:
    """Done and insight posts the owner has not OK'd yet: a correction not yet opened first, then the assistant's
    answers to the owner (on an ask of theirs, or a card they replied on), then the rest, each newest first by their
    own time or their thread's last message, however old, and the FYI ones last; past ANSWERS_MAX, the page says how
    many more wait."""
    marks = ",".join("?" * len(ANSWER_KINDS))
    titles = {page.slug: page.title for page in list_pages(conn)}
    answers: list[dict[str, object]] = []
    for row in conn.execute(
        f"""
        SELECT u.id, u.created_at, u.from_conversation, u.from_handle, u.kind, u.text, u.body, u.links, u.opened_at,
               u.ask_id, a.words AS ask_words, a.state AS ask_state, a.evidence_by, a.verified_at, u.thread_id,
               u.corrects_id, u.fyi, u.resolved_why
        FROM user_items u LEFT JOIN asks a ON a.id = u.ask_id
        WHERE u.source = 'agent' AND u.kind IN ({marks}) AND u.resolved_at IS NULL
        ORDER BY max(u.created_at, coalesce((
                     SELECT max(m.created_at) FROM messages m
                     WHERE m.thread_id = u.thread_id AND m.post_type IS NOT ? AND m.cancelled_at IS NULL
                 ), 0)) DESC,
                 u.id DESC
        """,
        (*sorted(ANSWER_KINDS), ACK_POST),
    ):
        if is_conversation_locked(conn, config, str(row["from_conversation"])):
            continue
        # A withdrawn correction that a later reply brought back is only a result now.
        corrects_id = row["corrects_id"] if row["resolved_why"] != WITHDRAWN else None
        # A status line someone replied on is a conversation now, so it keeps a card with its thread.
        is_fyi = bool(row["fyi"]) and row["thread_id"] is None
        message_type = CORRECTION if corrects_id is not None else FYI if is_fyi else RESULT
        is_checked = row["verified_at"] is not None and not is_verification_locked(conn, config, int(row["ask_id"]))
        thread = _load_answer_thread(conn, config, row["thread_id"])
        answers.append(
            {
                "id": row["id"],
                "ref": convert_item_id_to_answer_ref(int(row["id"])),
                "message_type": message_type,
                "corrects": _load_corrected_chain(conn, config, corrects_id),
                "corrected_by": None,
                "at": row["created_at"],
                "kind": row["kind"],
                "from": row["from_handle"],
                "text": row["text"],
                "body": row["body"] or "",
                "links": map_stored_links_to_card_links(row["links"], titles),
                "refs": find_text_links(config, url_of, titles, f"{row['text']}\n{row['body'] or ''}"),
                "unread": row["opened_at"] is None,
                "ask": {
                    "id": row["ask_id"],
                    "words": row["ask_words"],
                    "claimed_not_checked": row["ask_state"] == "done_claimed",
                    "checked_by": row["evidence_by"] if is_checked else None,
                    "checked_at": row["verified_at"] if is_checked else None,
                }
                if row["ask_id"] is not None
                else None,
                "can_reply": True,
                # The assistant is who the owner talks to; an ask holds the owner's own words, and a post's thread
                # starts with the owner's reply on its card. Leads' done posts and bridge's own notices fold below.
                "to_you": (
                    row["from_handle"] == config.assistant_handle
                    and (row["ask_id"] is not None or row["thread_id"] is not None or corrects_id is not None)
                )
                or any(line["who"] == config.assistant_handle for line in thread),
                "thread": thread,
            }
        )
    _mark_corrected_answers(conn, config, answers)
    answers.sort(
        key=lambda a: (
            not (a["message_type"] == CORRECTION and a["unread"]),
            a["message_type"] == FYI,
            not a["to_you"],
        )
    )
    return answers


def _mark_corrected_answers(conn: sqlite3.Connection, config: Config, answers: list[dict[str, object]]) -> None:
    """Each answer names its latest correction, open or OK'd, so an answer a late reply brings back stays struck; a
    withdrawn correction, or one from a locked session, marks nothing."""
    by_id = {a["id"]: a for a in answers}
    for row in conn.execute(
        """
        SELECT id, corrects_id, from_conversation FROM user_items
        WHERE corrects_id IN (SELECT value FROM json_each(?)) AND resolved_why IS NOT ? ORDER BY id
        """,
        (json.dumps(list(by_id)), WITHDRAWN),
    ):
        corrected = by_id.get(row["corrects_id"])
        if corrected is not None and not is_conversation_locked(conn, config, str(row["from_conversation"])):
            corrected["corrected_by"] = convert_item_id_to_answer_ref(int(row["id"]))


CORRECTED_CHAIN_MAX = 5


def _load_corrected_chain(
    conn: sqlite3.Connection, config: Config, corrects_id: int | None
) -> dict[str, object] | None:
    """The answer a correction corrects, by its title, and the earlier answers that one corrected in turn; a locked
    session's answer gives its number only. The chain stops at a withdrawn correction, as one OK does."""
    if corrects_id is None:
        return None
    refs: list[str] = []
    title = ""
    next_id: int | None = corrects_id
    while next_id is not None and len(refs) < CORRECTED_CHAIN_MAX:
        row = conn.execute(
            "SELECT text, corrects_id, from_conversation, resolved_why FROM user_items WHERE id = ?", (next_id,)
        ).fetchone()
        if row is None:
            break
        refs.append(convert_item_id_to_answer_ref(next_id))
        if len(refs) == 1 and not is_conversation_locked(conn, config, str(row["from_conversation"])):
            title = str(row["text"])
        next_id = row["corrects_id"] if row["resolved_why"] != WITHDRAWN else None
    return {"id": corrects_id, "refs": refs, "title": title}


def _load_answer_thread(conn: sqlite3.Connection, config: Config, thread_id: int | None) -> list[dict[str, object]]:
    if thread_id is None:
        return []
    return [
        {
            "id": row["id"],
            "at": row["created_at"],
            "who": row["from_handle"],
            "body": convert_owner_message_to_own_words(str(row["body"]))
            if row["from_conversation"] == USER_CONVERSATION
            else row["body"],
        }
        for row in conn.execute(
            """
            SELECT id, created_at, from_conversation, from_handle, body FROM messages
            WHERE thread_id = ? AND post_type IS NOT ? AND cancelled_at IS NULL ORDER BY id
            """,
            (thread_id, ACK_POST),
        )
        if not is_conversation_locked(conn, config, str(row["from_conversation"]))
    ]


def map_stored_links_to_card_links(stored: str | None, titles: dict[str, str]) -> list[dict[str, str]]:
    """A post's links as its card shows them: a link to one of our live pages (titles, by slug) by the page's title;
    a label that is only the host, which `--link URL` gives, left empty so the page shows the address short."""
    shown: list[dict[str, str]] = []
    for link in cast(list[dict[str, str]], json.loads(stored) if stored else []):
        url, label = link["url"], link.get("label") or ""
        if (slug := map_url_to_page_slug(url)) and slug in titles:
            label = titles[slug]
        elif label == urlsplit(url).netloc:
            label = ""
        shown.append({"url": url, "label": label})
    return shown


def find_text_links(
    config: Config, url_of: Callable[[str], str], titles: dict[str, str], text: str
) -> list[dict[str, str]]:
    """The PR, issue and /p/<slug> refs in a card's text that have a URL, as written; one without stays text."""
    spans = find_ref_spans(text, config.issue_prefixes, config.pr_short_names)
    found = [{"text": words, "url": url_of(ref)} for words, ref in spans]
    for words, slug in find_bare_page_refs(text):
        if slug in titles:
            found.append({"text": words, "url": words})
    return [link for link in found if link["url"]]


def _find_latest_instance_id(conn: sqlite3.Connection, surface: str | None) -> str | None:
    """Of ended ones too: it tells one downtime from the next."""
    row = conn.execute(
        "SELECT instance_id FROM instances WHERE surface = ? ORDER BY proc_start_ms DESC LIMIT 1", (surface,)
    ).fetchone()
    return str(row[0]) if row else None


def _load_undelivered_to_needs(conn: sqlite3.Connection, config: Config) -> list[dict[str, object]]:
    needs: list[dict[str, object]] = []
    for row in conn.execute(
        """
        SELECT m.id, m.body, r.handle, r.conversation_id,
               (SELECT i.surface FROM instances i WHERE i.conversation_id = r.conversation_id AND i.ended_at IS NULL
                ORDER BY i.proc_start_ms DESC LIMIT 1) AS surface
        FROM message_recipients r JOIN messages m ON m.id = r.message_id
        WHERE r.delivery_failed_at IS NOT NULL AND r.acked_at IS NULL AND m.cancelled_at IS NULL
          AND r.unproven_at IS NULL AND (m.from_conversation = ? OR m.post_type = ?)
          AND m.id NOT IN (SELECT answer_message_id FROM user_items WHERE answer_message_id IS NOT NULL)
        """,
        (USER_CONVERSATION, RELAYED_ANSWER),
    ):
        if is_conversation_locked(conn, config, str(row["conversation_id"])):
            continue
        needs.append(
            {
                "type": "undelivered",
                "dismiss_key": f"undelivered:{row['conversation_id']}:{row['id']}",
                "lead": row["handle"],
                "surface": row["surface"],
                "text": f"Your message has not reached {row['handle']}'s tab yet; it may hold a draft. Retrying.",
                "body": row["body"],
            }
        )
    return needs


def _load_assistant_undelivered_to_needs(conn: sqlite3.Connection, config: Config) -> list[dict[str, object]]:
    """Its tab cannot be told through itself."""
    return [
        {
            "type": "undelivered",
            "dismiss_key": f"undelivered-tab:{row['conversation_id']}:{row['oldest_message_id']}",
            "lead": row["handle"],
            "surface": row["surface"],
            "text": row["detail"],
        }
        for row in find_assistant_undelivered_notices(conn, config.assistant_handle)
    ]


def _load_room(
    conn: sqlite3.Connection,
    config: Config,
    now: int,
    url_of: Callable[[str], str],
    leads: list[Lead],
    authors: dict[str, str],
    worker_tasks: dict[str, str],
) -> list[dict[str, object]]:
    display = {lead.name: lead.display_name for lead in leads}

    def who(conversation: str, handle: str, owner: str | None) -> str:
        if owner:
            lead_name = display.get(owner, owner)
            task = worker_tasks.get(conversation, "")
            return f"{task} · {lead_name}" if task and not _UNNAMED_TASK_RE.search(task) else lead_name
        if conversation == USER_CONVERSATION or handle == config.assistant_handle:
            return handle.capitalize()
        return _load_tab_name(conn, conversation) or handle

    roots = conn.execute(
        """
        SELECT thread_id, max(id) AS last FROM messages
        WHERE thread_id IN (SELECT thread_id FROM messages WHERE board = 1) AND post_type IS NOT ?
        GROUP BY thread_id ORDER BY last DESC LIMIT ?
        """,
        (ACK_POST, ROOM_POSTS),
    ).fetchall()
    threads: dict[int, list[dict[str, object]]] = {}
    marks = ",".join("?" * len(roots)) or "NULL"
    lead_names = {lead.name for lead in leads}
    for row in conn.execute(
        f"""
        SELECT id, thread_id, reply_to, created_at, from_conversation, from_handle, body, post_type, thread_key, link,
               paused, topic
        FROM messages WHERE thread_id IN ({marks}) AND cancelled_at IS NULL ORDER BY id
        """,
        [r["thread_id"] for r in roots],
    ):
        conversation = str(row["from_conversation"])
        if is_conversation_locked(conn, config, conversation):
            continue
        handle = str(row["from_handle"])
        owner = authors.get(conversation) or (handle if handle in lead_names else None)
        post_type = None if row["post_type"] in DELIVERY_MARKS else row["post_type"]
        threads.setdefault(int(row["thread_id"]), []).append(
            {
                "id": row["id"],
                "reply_to": row["reply_to"],
                "at": row["created_at"],
                "from": row["from_handle"],
                "who": who(conversation, handle, owner),
                "lead": owner,
                "level": _map_post_to_level(conversation, handle, post_type, authors, lead_names, config),
                "body": convert_body_to_shown_text(str(row["body"]), (handle, owner)),
                "post_type": post_type,
                "thread_key": row["thread_key"],
                "topic": row["topic"],
                "link": row["link"],
                "paused": bool(row["paused"]),
            }
        )
    in_force = {str(c["resource"]) for c in _load_active_claims(conn, config, now, url_of)}

    def who_saw(conversation: str, handle: str) -> str:
        # An unnamed worker writes as its lead, but its receipt must not read as the lead having seen the post.
        if _UNNAMED_TASK_RE.search(worker_tasks.get(conversation, "")):
            return handle
        return who(conversation, handle, authors.get(conversation) or (handle if handle in lead_names else None))

    seen_by = _load_seen_by(conn, config, [str(p["id"]) for posts in threads.values() for p in posts], who_saw)
    room: list[dict[str, object]] = []
    for everything in threads.values():
        posts = [post for post in everything if post["post_type"] != ACK_POST]
        if not posts:
            continue
        acks = [post for post in everything if post["post_type"] == ACK_POST]
        acks_to: dict[object, list[dict[str, object]]] = {}
        for ack in acks:
            acks_to.setdefault(ack["reply_to"], []).append(ack)
        for post in posts:
            mine = acks_to.get(post["id"], [])
            names = [*seen_by.get(int(str(post["id"])), [])]
            names += [str(a["who"]) for a in mine if a["who"] not in names]
            post["seen_by"] = names
            post["acks"] = [{"who": a["who"], "body": a["body"]} for a in mine]
        levels = {post["level"] for post in posts}
        # A status line that drew a real answer is a conversation, and the owner asked to see leads talking.
        if any(" ".join(str(a["body"]).lower().split()).strip(" .") != NOTHING_FOR_ME for a in acks):
            levels.add("message")
        names = sorted({str(post["lead"]) for post in posts if post["lead"]})
        room.append(
            {
                "kind": "post",
                "at": posts[-1]["at"],
                **posts[0],
                "level": "message" if "message" in levels else "line",
                "leads": names,
                "replies": posts[1:],
            }
        )
    for row in conn.execute(
        """
        SELECT l.resource, l.holder_conversation, l.holder_handle, l.reason, l.taken_at, l.ended_at, l.end_kind,
               l.taken_at AS at
        FROM claim_log l
        WHERE l.taken_at > ? OR l.ended_at > ?
        """,
        (now - CLAIM_LINES_FOR_MS, now - CLAIM_LINES_FOR_MS),
    ):
        conversation = str(row["holder_conversation"])
        if is_conversation_locked(conn, config, conversation):
            continue
        ended = row["end_kind"]
        if not ended and row["resource"] not in in_force:
            continue
        handle = str(row["holder_handle"])
        owner = authors.get(conversation) or (handle if handle in lead_names else None)
        room.append(
            {
                "kind": "claim",
                "level": "line",
                "at": row["taken_at"],
                "from": row["holder_handle"],
                "who": who(conversation, handle, owner),
                "leads": [owner] if owner else [],
                "resource": row["resource"],
                "label": _convert_resource_to_label(str(row["resource"])),
                "reason": row["reason"],
                "state": ended or "held",
                "url": url_of(str(row["resource"])),
            }
        )
    return sorted(room, key=lambda item: int(str(item["at"])))[-ROOM_POSTS:]


def convert_body_to_shown_text(body: str, author_names: tuple[str | None, ...]) -> str:
    """Leads sign their posts ("Ada: Ada: …", "Access (Ben): …"), and the page names the author above the text."""
    names = {name.lower() for name in author_names if name}
    shown = body
    while match := _SIGNATURE_RE.match(shown):
        rest = shown[match.end() :]
        signer = (match.group(2) or match.group(1)).strip().lower()
        if signer not in names or not rest.strip():
            break
        shown = rest
    return shown


def _load_tab_name(conn: sqlite3.Connection, conversation: str) -> str | None:
    row = conn.execute(
        """
        SELECT s.tab_name FROM conversations c JOIN instances i ON i.instance_id = c.instance_id
        JOIN surfaces s ON s.surface = i.surface WHERE c.conversation_id = ?
        """,
        (conversation,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _load_seen_by(
    conn: sqlite3.Connection,
    config: Config,
    message_ids: list[str],
    who_saw: Callable[[str, str], str],
) -> dict[int, list[str]]:
    """Only what really reached a session: a row is written at sending, and offered_at when a hook delivers it."""
    marks = ",".join("?" * len(message_ids)) or "NULL"
    seen: dict[int, list[str]] = {}
    for row in conn.execute(
        f"""
        SELECT message_id, conversation_id, handle FROM message_recipients
        WHERE message_id IN ({marks}) AND (offered_at IS NOT NULL OR acked_at IS NOT NULL) ORDER BY handle
        """,
        message_ids,
    ):
        conversation, handle = str(row["conversation_id"]), str(row["handle"])
        if is_conversation_locked(conn, config, conversation) or conversation == USER_CONVERSATION:
            continue
        names = seen.setdefault(int(row["message_id"]), [])
        name = who_saw(conversation, handle)
        if name not in names:
            names.append(name)
    return seen


def _map_post_to_level(
    conversation: str,
    handle: str,
    post_type: str | None,
    authors: dict[str, str],
    lead_names: set[str],
    config: Config,
) -> str:
    """A message is someone on the team saying something; status lines and everyone else stay barely visible."""
    if conversation == SYSTEM_CONVERSATION or post_type not in _MESSAGE_POST_TYPES:
        return "line"
    team = conversation == USER_CONVERSATION or handle == config.assistant_handle
    return "message" if team or conversation in authors or handle in lead_names else "line"


def _convert_resource_to_label(resource: str) -> str:
    kind, _, value = resource.partition(":")
    if kind == "branch":
        return value.rpartition(":")[2]
    return map_ref_to_label(resource) if kind in ("pr", "gh-issue", "issue") else value or resource


def _load_hotspots(
    conn: sqlite3.Connection, config: Config, now: int, url_of: Callable[[str], str]
) -> dict[str, object]:
    @cache
    def shown(conversation_id: str) -> bool:
        return not is_conversation_locked(conn, config, conversation_id)

    hotspots = load_hotspots(conn, now, shown)
    display = {lead.name: lead.display_name for lead in list_leads(conn, include_retired=True)}
    return {
        "resources": [
            {"resource": r, "label": _convert_resource_to_label(r), "url": url_of(r), "count": n}
            for r, n in hotspots.resources
        ],
        "pairs": [{"a": display.get(a, a), "b": display.get(b, b), "count": n} for a, b, n in hotspots.pairs],
    }


def _load_active_claims(
    conn: sqlite3.Connection, config: Config, now: int, url_of: Callable[[str], str]
) -> list[dict[str, object]]:
    active = [claim for _, claim in _load_active_claims_by_holder(conn, config, now, url_of)]
    return sorted(active, key=lambda claim: (claim["kind"] in ("pr", "branch"), str(claim["resource"])))


def _load_active_claims_by_holder(
    conn: sqlite3.Connection, config: Config, now: int, url_of: Callable[[str], str]
) -> list[tuple[str, dict[str, object]]]:
    """Only claims in force: a lapsed one is for its holder to settle, and the user is not asked."""
    active: list[tuple[str, dict[str, object]]] = []
    for row in list_claims(conn):
        if is_conversation_locked(conn, config, str(row["holder_conversation"])):
            continue
        if not row["live"] or int(row["expires_at"]) < now:
            continue
        active.append(
            (
                str(row["holder_conversation"]),
                {
                    "resource": row["resource"],
                    "kind": str(row["resource"]).partition(":")[0],
                    "label": _convert_resource_to_label(str(row["resource"])),
                    "holder": row["holder_handle"],
                    "reason": row["reason"],
                    "acquired_at": row["acquired_at"],
                    "url": url_of(str(row["resource"])),
                },
            )
        )
    return active
