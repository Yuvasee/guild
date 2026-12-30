import json
import re
import sqlite3
from collections.abc import Generator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_leads import Team

from bridge.asks import add_ask
from bridge.board import Party, resolve_handle, retarget_open_messages, send_message
from bridge.capacity import (
    BUSY,
    FINISHED,
    IDLE_FOR_MS,
    SIGNAL_REPEAT_MS,
    WAITS,
    assess_leads,
    convert_load_to_signal,
    convert_loads_to_team_line,
    map_chunk_to_verdict,
    map_pr_to_verdict,
    park_room,
    read_owner_presence,
    record_owner_off,
    record_owner_on,
    send_capacity_signals,
    send_idle_work_nudges,
    send_silent_worker_wakes,
    send_stale_focus_nudges,
    send_tabless_host_worker_notices,
    send_waiting_mail_notices,
)
from bridge.cli_board import print_wake_lines
from bridge.config import Config
from bridge.db import connect
from bridge.feed import LEAD_TO_WORKER, NEXT_TURN, WORKER_TO_WORKER, take_ripe_batches
from bridge.host_workers import HostWorker
from bridge.leads import LeadWork, lead_dir, set_lead_domains, write_notes
from bridge.procinfo import ProcessRow
from bridge.review_queue import PUBLISHED, WAITING_FOR_OWNER, WAITING_FOR_YOU
from bridge.workers import queue_worker_launch

CONFIG = Config(owner_name="the owner", assistant_handle="aide", work_timezone="UTC")
WORKDAY_NOON = int(datetime(2026, 11, 9, 12, 0, tzinfo=UTC).timestamp() * 1000)
WEEKEND_NOON = int(datetime(2026, 11, 7, 12, 0, tzinfo=UTC).timestamp() * 1000)
HOUR = 3_600_000


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[sqlite3.Connection]:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    c = connect(tmp_path / "bridge.db")
    yield c
    c.close()


def add_session(conn: sqlite3.Connection, handle: str, tab: str, status: str, since: int, pid: int) -> None:
    conn.execute(
        "INSERT INTO surfaces (surface, agterm_session, handle, updated_at) VALUES (?, ?, ?, 0)", (handle, tab, handle)
    )
    conn.execute(
        """
        INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, status, first_seen_at,
                               last_observed_at, last_activity_at)
        VALUES (?, ?, 0, ?, ?, ?, 0, 0, ?)
        """,
        (f"i-{handle}", pid, f"conv-{handle}", handle, status, since),
    )


def add_lead(conn: sqlite3.Connection, name: str, domains: list[str], status: str = "idle", since: int = 0) -> None:
    add_session(conn, name, f"TAB-{name}", status, since, pid=100 + len(name))
    conn.execute(
        "INSERT INTO leads (name, display_name, scope, linear_refs, tint, surface, created_at, domains) "
        "VALUES (?, ?, 'scope', '[]', 'blue', ?, 0, ?)",
        (name, name.capitalize(), name, json.dumps(domains)),
    )


def add_issue(conn: sqlite3.Connection, key: str, state_type: str, assignee: str | None = None) -> None:
    data = {"title": f"title {key}", "state": state_type.capitalize(), "state_type": state_type, "assignee": assignee}
    conn.execute(
        "INSERT INTO enrichment (ref, data, fetched_at, ok_at) VALUES (?, ?, 0, 0)",
        (f"issue:{key}", json.dumps(data)),
    )


def add_pr(conn: sqlite3.Connection, ref: str, state: str) -> None:
    conn.execute(
        "INSERT INTO enrichment (ref, data, fetched_at, ok_at) VALUES (?, ?, 0, 0)", (ref, json.dumps({"state": state}))
    )


def tree(workers: dict[str, int]) -> dict[str, object]:
    sessions = [
        {"id": f"W-{lead}-{n}", "name": f"task {n}", "parent": f"TAB-{lead}", "status": "completed"}
        for lead, count in workers.items()
        for n in range(count)
    ]
    return {"workspaces": [{"name": "TEAM", "sessions": sessions}]}


def test_the_night_and_morning_words_decide_and_the_work_clock_covers_silence(conn: sqlite3.Connection) -> None:
    assert not read_owner_presence(conn, CONFIG, WORKDAY_NOON).off
    assert read_owner_presence(conn, CONFIG, WEEKEND_NOON).off
    record_owner_off(conn, "guild dream", WORKDAY_NOON - HOUR)
    assert read_owner_presence(conn, CONFIG, WORKDAY_NOON).off
    record_owner_on(conn, "guild day", WORKDAY_NOON - 1)
    assert not read_owner_presence(conn, CONFIG, WORKDAY_NOON).off
    record_owner_off(conn, "guild dream --wait-all", WORKDAY_NOON)
    assert read_owner_presence(conn, CONFIG, WORKDAY_NOON + 1).off
    later_weekend = WEEKEND_NOON + 7 * 24 * HOUR
    presence = read_owner_presence(conn, CONFIG, later_weekend)
    assert presence.off and "no night or morning word in 24 h" in presence.why


def test_a_chunk_waits_only_when_no_ref_is_busy() -> None:
    queue: dict[str, dict[str, object]] = {
        "pr:o/r#1": {"group": WAITING_FOR_YOU, "state": WAITING_FOR_OWNER, "reviews_gap": None},
        "pr:o/r#2": {"group": PUBLISHED, "state": "published"},
        "pr:o/r#3": {"group": WAITING_FOR_YOU, "state": WAITING_FOR_OWNER, "reviews_gap": "Claude review missing"},
    }
    enrichment: dict[str, dict[str, object]] = {
        "pr:o/r#4": {"state": "MERGED"},
        "pr:o/r#5": {"state": "CLOSED"},
        "issue:PROJ-1": {"state": "In Progress", "state_type": "started", "linked_complete": True, "linked_prs": [
            {"ref": "pr:o/r#9", "status": "merged"}]},
        "issue:PROJ-4": {"state": "In Progress", "state_type": "started", "linked_complete": False, "linked_prs": [
            {"ref": "pr:o/r#9", "status": "merged"}]},
        "issue:PROJ-2": {"state": "Todo", "state_type": "unstarted", "linked_prs": []},
        "issue:PROJ-3": {"state": "Done", "state_type": "completed"},
    }  # fmt: skip

    def verdict(*refs: str, waited: dict[str, str] | None = None) -> str:
        return map_chunk_to_verdict(LeadWork("c", refs), queue, enrichment, waited or {}, CONFIG).verdict

    assert verdict("pr:o/r#1", "pr:o/r#2", "pr:o/r#4") == WAITS
    assert verdict("pr:o/r#1", "pr:o/r#3") == BUSY
    assert verdict("issue:PROJ-1") == WAITS
    assert verdict("issue:PROJ-4") == BUSY
    assert verdict("issue:PROJ-2") == BUSY
    assert verdict("issue:PROJ-2", waited={"issue:PROJ-2": "ask #4 waits on approval"}) == WAITS
    assert verdict("pr:o/r#5", "issue:PROJ-3") == FINISHED
    assert verdict("pr:o/r#77") == BUSY
    assert verdict() == BUSY


def test_a_published_pr_waiting_on_a_re_review_names_who_in_its_chunk_verdict() -> None:
    queue: dict[str, dict[str, object]] = {
        "pr:o/r#2": {"group": PUBLISHED, "state": "published", "rereview_since": {"cy": 1000}},
    }
    assert map_pr_to_verdict("pr:o/r#2", queue, {}, CONFIG) == (WAITS, "published, waiting on cy to re-review")


def test_an_idle_lead_under_the_planned_cap_gets_unclaimed_items_of_its_domains(conn: sqlite3.Connection) -> None:
    now = WORKDAY_NOON
    add_lead(conn, "alex", ["data", "P-PROJ-41"], since=now - IDLE_FOR_MS - 1)
    add_lead(conn, "charlie", ["data"], status="active", since=now)
    conn.execute(
        "INSERT INTO project_priority (position, name, issue_keys, set_at, set_by) VALUES "
        '(0, \'data\', \'["PROJ-1", "PROJ-2", "PROJ-3", "PROJ-4", "PROJ-5"]\', 0, \'aide\'), '
        "(1, 'other', '[\"PROJ-9\"]', 0, 'aide')"
    )
    add_issue(conn, "PROJ-1", "started", "Owner")
    add_issue(conn, "PROJ-2", "completed")
    add_issue(conn, "PROJ-3", "backlog")
    add_issue(conn, "PROJ-4", "unstarted")
    add_issue(conn, "PROJ-9", "backlog")
    conn.execute(
        "INSERT INTO lead_work (lead, name, refs, created_at, updated_at) VALUES ('charlie', 'x', ?, 0, 0)",
        (json.dumps(["issue:PROJ-4"]),),
    )
    loads = {load.lead.name: load for load in assess_leads(conn, CONFIG, now, tree({"alex": 3, "charlie": 1}))}
    alex = loads["alex"]
    assert alex.reason_key == "idle" and alex.workers == 3 and alex.load == "idle"
    assert [s.key for s in alex.suggestions] == ["PROJ-3", "PROJ-1"]
    assert alex.suggestions[0].shared_with == ("charlie",)
    assert any("P-PROJ-41" in note for note in alex.notes)
    assert loads["charlie"].reason_key is None and loads["charlie"].load == "working"
    text = convert_load_to_signal(alex)
    assert "3/5 workers" in text and 'PROJ-3 "title PROJ-3" (data, Backlog, unassigned; shared with charlie)' in text
    assert convert_loads_to_team_line(list(loads.values())) == ("team load: 4/10 worker slots, 40%; target 80%")
    at_planned_cap = assess_leads(conn, CONFIG, now, tree({"alex": 4}))[0]
    assert at_planned_cap.reason_key is None and "the last slot stays for urgent work" in str(
        at_planned_cap.not_flagged_why
    )
    assert assess_leads(conn, CONFIG, now, None)[0].reason_key is None
    queue_worker_launch({"parent": "TAB-alex", "name": "next", "cwd": "/", "command": "x", "requested_by": "alex"})
    assert assess_leads(conn, CONFIG, now, tree({"alex": 3}))[0].workers == 4


def test_signals_go_to_the_assistant_once_per_reason_and_never_while_the_owner_is_off(
    conn: sqlite3.Connection,
) -> None:
    now = WORKDAY_NOON
    add_session(conn, "aide", "TAB-X", "idle", 0, pid=999)
    add_lead(conn, "alex", [], since=now - IDLE_FOR_MS)

    def send(at: int, workers: int = 0) -> int:
        return len(send_capacity_signals(conn, CONFIG, at, assess_leads(conn, CONFIG, at, tree({"alex": workers}))))

    record_owner_off(conn, "guild dream", now - HOUR)
    assert send(now) == 0
    record_owner_on(conn, "guild day", now - 1)
    assert send(now) == 1
    body = conn.execute("SELECT body FROM messages ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert body.startswith("Alex has room for planned work") and "guild lead domains alex" in body
    assert send(now + HOUR) == 0
    park_room(conn, "alex", now + 72 * HOUR)
    assert send(now + 48 * HOUR) == 0, "a lead parked on purpose gets no room notice"
    park_room(conn, "alex", None)
    conn.execute(
        "INSERT INTO lead_work (lead, name, refs, created_at, updated_at) VALUES ('alex', 'ended', ?, 0, 0)",
        (json.dumps(["issue:PROJ-3"]),),
    )
    add_issue(conn, "PROJ-3", "completed")
    assert send(now + HOUR) == 0, "a finished chunk alone is no new reason"
    conn.execute(
        "INSERT INTO lead_work (lead, name, refs, created_at, updated_at) VALUES ('alex', 'shipped', ?, 0, 0)",
        (json.dumps(["pr:o/r#4"]),),
    )
    conn.execute(
        "INSERT INTO enrichment (ref, data, fetched_at, ok_at) VALUES ('pr:o/r#4', '{\"state\": \"MERGED\"}', 0, 0)"
    )
    assert send(now + HOUR) == 1
    assert send(now + HOUR + SIGNAL_REPEAT_MS - 1) == 0
    conn.execute("UPDATE enrichment SET data = '{\"state\": \"CLOSED\"}' WHERE ref = 'pr:o/r#4'")
    conn.execute(
        "INSERT INTO enrichment (ref, data, fetched_at, ok_at) VALUES ('pr:o/r#5', '{\"state\": \"MERGED\"}', 0, 0)"
    )
    conn.execute("UPDATE lead_work SET refs = '[\"pr:o/r#5\"]' WHERE name = 'shipped'")
    assert send(now + HOUR + SIGNAL_REPEAT_MS - 1) == 1, "another wait cause is a changed reason"
    assert send(now + 4 * HOUR + SIGNAL_REPEAT_MS) == 1
    assert send(now + 9 * HOUR, workers=4) == 0


def test_an_active_lead_whose_chunks_all_ended_has_no_room(conn: sqlite3.Connection) -> None:
    add_lead(conn, "alex", [], status="active", since=WORKDAY_NOON)
    add_issue(conn, "PROJ-3", "completed")
    conn.execute(
        "INSERT INTO lead_work (lead, name, refs, created_at, updated_at) VALUES ('alex', 'ended', ?, 0, 0)",
        (json.dumps(["issue:PROJ-3"]),),
    )
    load = assess_leads(conn, CONFIG, WORKDAY_NOON, tree({"alex": 0}))[0]
    assert load.reason_key is None and load.load == "working"


def test_domains_are_set_by_the_lead_or_assistant_and_shown_to_anyone(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    done = team.guild("lead", "domains", "alex", "data", "P-PROJ-41", pid=team.a)
    assert done.returncode == 0 and "Alex: data, P-PROJ-41" in done.stdout
    assert "'data' is neither a priority project" in done.stderr
    refused = team.guild("lead", "domains", "alex", "other", pid=team.b)
    assert refused.returncode == 2 and "only aide or Alex" in refused.stderr
    shown = team.guild("lead", "domains", "alex", pid=team.b)
    assert "Alex: data, P-PROJ-41" in shown.stdout
    day = team.guild("day")
    assert "team load: 0/5 worker slots, 0%; target 80%" in day.stdout
    assert "Alex: " in day.stdout and "0/5 workers; next: nothing to suggest" in day.stdout
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT owner_on_by FROM owner_presence").fetchone()[0] == "guild day"
    capacity = team.guild("capacity")
    assert capacity.returncode == 0 and "dry run: nothing is sent" in capacity.stdout


def test_domains_are_capped(conn: sqlite3.Connection) -> None:
    add_lead(conn, "alex", [])
    assert set_lead_domains(conn, "alex", [" data  readiness ", "data readiness"]).domains == ("data readiness",)
    with pytest.raises(Exception, match="at most"):
        set_lead_domains(conn, "alex", ["x" * 65])


def test_a_domain_the_config_names_a_parallel_stream_reads_so_with_its_own_backlog(
    conn: sqlite3.Connection,
) -> None:
    now = WORKDAY_NOON
    add_lead(conn, "eli", ["tooling"], since=now - IDLE_FOR_MS - 1)
    add_lead(conn, "quinn", ["Tooling", "data"], since=now - IDLE_FOR_MS - 1)
    add_lead(conn, "fay", ["infra"], since=now - IDLE_FOR_MS - 1)
    conn.execute(
        "INSERT INTO project_priority (position, name, issue_keys, set_at, set_by) VALUES "
        "(0, 'data', '[\"PROJ-3\"]', 0, 'aide')"
    )
    add_issue(conn, "PROJ-3", "backlog")
    queue = "QUEUE after these: enabling-PR check; judge dream rules; " + "more items; " * 40
    write_notes(lead_dir("eli"), f"# Eli\nRules: keep it small.\n{queue}\nOther line\n")

    add_lead(conn, "denis", ["partner-export"], since=now - IDLE_FOR_MS - 1)
    config = replace(CONFIG, parallel_streams=("tooling", "infra"))

    loads = {load.lead.name: load for load in assess_leads(conn, config, now, tree({}))}
    eli, quinn, fay, denis = (convert_load_to_signal(loads[n]) for n in ("eli", "quinn", "fay", "denis"))

    assert "'partner-export' is not a priority project" in denis, "only a named stream is one"
    assert "parallel stream" not in denis
    assert "tooling is a parallel stream outside the cycle's priority projects" in eli
    assert "Its own backlog (from its notes): QUEUE after these: enabling-PR check; judge dream rules;" in eli
    backlog = eli.split("Its own backlog (from its notes): ", 1)[1]
    assert len(backlog) <= 300 and backlog.endswith("…")
    assert "Next in its domains: 1) PROJ-3" in quinn and "Tooling is a parallel stream" in quinn
    assert "It loads itself from its own backlog; ask it for its list." in fay
    assert all("not a priority project" not in text for text in (eli, quinn, fay))


def test_an_idle_lead_with_work_that_waits_on_nobody_is_told_once_per_idle_spell(conn: sqlite3.Connection) -> None:
    now = WORKDAY_NOON
    add_lead(conn, "alex", [], since=now - IDLE_FOR_MS)

    def nudge(at: int, workers: int = 0) -> list[str]:
        sent = send_idle_work_nudges(conn, CONFIG, at, assess_leads(conn, CONFIG, at, tree({"alex": workers})))
        return [str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]) for mid, _ in sent]

    assert nudge(now) == [], "idle with nothing queued is not told"
    ask = add_ask(conn, "alex", "aide", "words", "tab", [], 1)
    assert nudge(now - 1) == [], "idle under 20 minutes"
    unknown = send_idle_work_nudges(conn, CONFIG, now, assess_leads(conn, CONFIG, now, None))
    assert unknown == [], "with agterm silent its workers may be busy on the ask"
    conn.execute("UPDATE instances SET status = 'active' WHERE surface = 'alex'")
    loads = assess_leads(conn, CONFIG, now, tree({"alex": 0}))
    conn.execute("UPDATE instances SET status = 'idle' WHERE surface = 'alex'")
    assert send_idle_work_nudges(conn, CONFIG, now, [replace(loads[0], load="idle", idle_for_ms=IDLE_FOR_MS - 5)]) == []
    suite = [
        ProcessRow(500, 104, "/bin/zsh -c source ~/.claude/shell-snapshots/snapshot-zsh-1.sh && pytest"),
        ProcessRow(501, 500, "python -m pytest -q"),
    ]
    with mock.patch("bridge.capacity.read_process_table", return_value=suite):
        assert nudge(now) == [], "waiting on its own background run, such as a test suite, is not idle"
    assert nudge(now) == [
        f"You have been idle 20m with work waiting: asks #{ask.id} wait on nobody (`guild ask list`). Start the next "
        "item, or mark what blocks it (`guild ask wait`)."
    ]
    assert nudge(now + HOUR) == [], "once per idle spell"
    conn.execute("UPDATE asks SET wait_on = 'owner'")
    conn.execute("UPDATE instances SET last_activity_at = ? WHERE surface = 'alex'", (now + 2 * HOUR,))
    assert nudge(now + 3 * HOUR) == [], "an ask that waits on someone is no work for it"
    write_notes(lead_dir("alex"), "- QUEUE: PROJ-8 export, then PROJ-9\n")
    (queued,) = nudge(now + 3 * HOUR)
    assert "with work waiting: your notes' - QUEUE: PROJ-8 export, then PROJ-9." in queued
    conn.execute("UPDATE instances SET last_activity_at = ? WHERE surface = 'alex'", (now + 4 * HOUR,))
    record_owner_off(conn, "guild dream", now + 4 * HOUR)
    assert nudge(now + 5 * HOUR) == [], "held while the owner is off"


def test_a_leads_focus_line_six_hours_old_with_turns_since_is_told_once_per_focus(conn: sqlite3.Connection) -> None:
    now = WORKDAY_NOON
    add_lead(conn, "alex", [])
    conn.execute(
        "INSERT INTO conversations (conversation_id, focus, focus_at, first_seen_at, last_seen_at) "
        "VALUES ('conv-alex', 'PROJ-8 export', ?, 0, ?)",
        (now - 7 * HOUR, now - 2 * HOUR),
    )

    def nudge(at: int) -> list[str]:
        sent = send_stale_focus_nudges(conn, CONFIG, at)
        return [str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]) for mid, _ in sent]

    assert nudge(now) == [], "no turn ended after it went stale"
    conn.execute("UPDATE conversations SET last_seen_at = ?", (now - HOUR,))
    assert nudge(now) == [
        'Your focus line is 7 h old: "PROJ-8 export". If it is not what you do now: '
        '`bridge focus "<your current task>"`.'
    ]
    conn.execute("UPDATE conversations SET last_seen_at = ?", (now,))
    assert nudge(now + HOUR) == [], "once per focus line"
    conn.execute("UPDATE conversations SET focus = 'PROJ-9', focus_at = ?", (now - 6 * HOUR - 1,))
    assert len(nudge(now + HOUR)) == 1, "a new focus line that goes stale is told again"


def test_the_owners_own_message_after_the_night_word_means_on(conn: sqlite3.Connection) -> None:
    config = Config(owner_name="the owner", user_alias="owner", assistant_handle="aide", work_timezone="UTC")
    record_owner_off(conn, "guild dream --wait-all", WORKDAY_NOON - 10 * HOUR)
    insert = (
        "INSERT INTO messages (created_at, from_conversation, from_handle, kind, body) VALUES (?, ?, ?, 'info', 'x')"
    )
    conn.execute(insert, (WORKDAY_NOON - HOUR, "c1", "lead-x"))
    assert read_owner_presence(conn, config, WORKDAY_NOON).off, "a session's message is not the owner's"
    conn.execute(insert, (WORKDAY_NOON - 2 * HOUR, "dash", "owner"))
    presence = read_owner_presence(conn, config, WORKDAY_NOON)
    assert not presence.off and "after the night word" in presence.why
    record_owner_off(conn, "guild dream --wait-all", WORKDAY_NOON - HOUR // 2)
    assert read_owner_presence(conn, config, WORKDAY_NOON).off, "a night word after the message wins"


def test_a_worker_idle_and_silent_30_minutes_after_its_leads_latest_message_wakes_the_lead_once(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bridge.capacity.read_process_table", lambda: list[ProcessRow]())
    now = WORKDAY_NOON
    minute = 60_000
    add_lead(conn, "alex", [])
    add_session(conn, "wren", "W-wren", "idle", now + 5 * minute, pid=300)
    conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-wren', 'TAB-alex')")

    def send(sender: str, to: str, at: int, post_type: str | None = None) -> int:
        result = send_message(conn, Party(f"conv-{sender}", sender), [resolve_handle(conn, to)], "info", "words", at)
        conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (post_type, result.message_id))
        return result.message_id

    def wake(at: int) -> list[str]:
        sent = send_silent_worker_wakes(conn, CONFIG, at)
        return [str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]) for mid, _ in sent]

    send(sender="alex", to="wren", at=now - minute, post_type=LEAD_TO_WORKER)
    latest = send(sender="alex", to="wren", at=now, post_type=LEAD_TO_WORKER)
    assert wake(now + 29 * minute) == [], "under 30 minutes"
    conn.execute("UPDATE instances SET status = 'active' WHERE surface = 'wren'")
    assert wake(now + 31 * minute) == [], "an active worker works on it"
    conn.execute(
        "UPDATE instances SET status = 'idle', last_activity_at = ? WHERE surface = 'wren'", (now + 25 * minute,)
    )
    assert wake(now + 31 * minute) == [], "idle under 10 minutes"
    conn.execute("UPDATE instances SET last_activity_at = ? WHERE surface = 'wren'", (now + 5 * minute,))
    assert wake(now + 31 * minute) == [
        f"wren has not answered your message #{latest} for 31m (it has been idle for 26m). "
        "If you told it to wait, this needs nothing."
    ], "the lead's latest message only"
    assert wake(now + 3 * HOUR) == [], "once per message"

    send(sender="alex", to="wren", at=now + 4 * HOUR, post_type=LEAD_TO_WORKER)
    send(sender="wren", to="alex", at=now + 5 * HOUR)
    assert wake(now + 6 * HOUR) == [], "anything from the worker to the lead answers it"

    send(sender="alex", to="wren", at=now + 7 * HOUR, post_type=LEAD_TO_WORKER)
    conn.execute("DELETE FROM tab_parents WHERE agterm_session = 'W-wren'")
    assert wake(now + 8 * HOUR) == [], "a closed worker left the lead's tree"
    conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-wren', 'TAB-alex')")
    conn.execute("UPDATE instances SET ended_at = ? WHERE surface = 'wren'", (now + 8 * HOUR,))
    assert wake(now + 8 * HOUR) == [], "a worker with no live session left too"


def test_a_silent_worker_wake_skips_a_message_that_starts_with_fyi_and_keeps_one_that_asks_for_work(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bridge.capacity.read_process_table", lambda: list[ProcessRow]())
    now = WORKDAY_NOON
    minute = 60_000
    add_lead(conn, "alex", [])
    add_session(conn, "wren", "W-wren", "idle", now, pid=300)
    conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-wren', 'TAB-alex')")

    def send(body: str, at: int) -> int:
        result = send_message(conn, Party("conv-alex", "alex"), [resolve_handle(conn, "wren")], "info", body, at)
        conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (LEAD_TO_WORKER, result.message_id))
        return result.message_id

    def woken_message_ids(at: int) -> list[int]:
        sent = send_silent_worker_wakes(conn, CONFIG, at)
        bodies = [str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]) for mid, _ in sent]
        return [int(re.findall(r"message #(\d+)", body)[0]) for body in bodies]

    for index, body in enumerate(
        ["FYI: rule changed, nothing to do", "fyi rule changed", "FYI", "FYI, the doc is synced"]
    ):
        send(body, now - 2 * minute + index)
        assert woken_message_ids(now + 40 * minute) == [], body
    lookalike = send("FYIs are not work, but this is: push the fix", now - minute)
    assert woken_message_ids(now + 40 * minute) == [lookalike], "a word that only starts with FYI is not an FYI"
    work = send("Push the fix and report. FYI the CI is slow", now)
    assert woken_message_ids(now + 40 * minute) == [work], "FYI inside the text, not at its start, is work"


def test_a_silent_worker_wake_skips_a_locked_lead_a_settled_or_old_message_and_waits_for_an_absent_lead(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bridge.capacity.read_process_table", lambda: list[ProcessRow]())
    now = WORKDAY_NOON
    add_lead(conn, "alex", [])
    add_session(conn, "wren", "W-wren", "idle", now - 26 * HOUR, pid=300)
    conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-wren', 'TAB-alex')")

    def send(at: int) -> int:
        result = send_message(conn, Party("conv-alex", "alex"), [resolve_handle(conn, "wren")], "info", "words", at)
        conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (LEAD_TO_WORKER, result.message_id))
        return result.message_id

    def wake(at: int) -> list[str]:
        sent = send_silent_worker_wakes(conn, CONFIG, at)
        return [str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]) for mid, _ in sent]

    send(now - 25 * HOUR)
    assert wake(now) == [], "over 24 h old"

    for column in ("done_at", "declined_at"):
        message = send(now)
        conn.execute(f"UPDATE message_recipients SET {column} = ? WHERE message_id = ?", (now, message))
        assert wake(now + HOUR) == [], f"{column}: the worker settled it"
        now += 2 * HOUR

    message = send(now)
    board = send_message(conn, Party("conv-wren", "wren"), [resolve_handle(conn, "alex")], "info", "all", now + 1)
    conn.execute("UPDATE messages SET board = 1 WHERE id = ?", (board.message_id,))
    conn.execute("UPDATE surfaces SET tab_name = 'alex 🔒' WHERE surface = 'alex'")
    assert wake(now + HOUR) == [], "a locked lead tab"
    conn.execute("UPDATE surfaces SET tab_name = 'alex' WHERE surface = 'alex'")
    conn.execute("UPDATE instances SET ended_at = ? WHERE surface = 'alex'", (now,))
    assert wake(now + HOUR) == [], "no lead session to tell"
    assert conn.execute("SELECT count(*) FROM signal_posts").fetchone()[0] == 0, "nothing recorded while untold"
    conn.execute("UPDATE instances SET ended_at = NULL WHERE surface = 'alex'")
    assert wake(now + 2 * HOUR) == [  # a board post from the worker is no answer
        f"wren has not answered your message #{message} for 2h00m (it has been idle for 32h00m). "
        "If you told it to wait, this needs nothing."
    ]
    assert wake(now + 2 * HOUR + 5 * 60_000) == [], "told once the lead is back, then never again"


def test_a_silent_worker_wake_follows_the_recipients_conversation_and_its_newest_session(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = WORKDAY_NOON
    rows: list[ProcessRow] = []
    monkeypatch.setattr("bridge.capacity.read_process_table", lambda: rows)
    add_lead(conn, "alex", [])
    add_session(conn, "wren", "W-wren", "idle", now - HOUR, pid=300)
    conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-wren', 'TAB-alex')")

    def send(sender: str, at: int, to: str = "wren", post_type: str | None = LEAD_TO_WORKER) -> int:
        result = send_message(conn, Party(f"conv-{sender}", sender), [resolve_handle(conn, to)], "info", "words", at)
        conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (post_type, result.message_id))
        return result.message_id

    def wake(at: int) -> int:
        return len(send_silent_worker_wakes(conn, CONFIG, at))

    earlier = send("alex", now)
    later = send("alex", now + 1)
    conn.execute("UPDATE messages SET cancelled_at = ? WHERE id = ?", (now + 2, later))
    rows[:] = [
        ProcessRow(500, 300, "/bin/zsh -c source ~/.claude/shell-snapshots/snapshot-zsh-1.sh && pytest"),
        ProcessRow(501, 500, "python -m pytest -q"),
    ]
    assert wake(now + HOUR) == 0, "idle on its own background run, such as a test suite"
    rows.clear()
    conn.execute("UPDATE surfaces SET tab_name = 'wren 🔒' WHERE surface = 'wren'")
    assert wake(now + HOUR) == 0, "a locked worker tab"
    conn.execute("UPDATE surfaces SET tab_name = 'wren' WHERE surface = 'wren'")
    conn.execute(
        "INSERT INTO instances (instance_id, pid, proc_start_ms, conversation_id, surface, status, first_seen_at, "
        "last_observed_at) VALUES ('i-wren-2', 301, 5, 'conv-wren', 'wren', 'active', 0, 0)"
    )
    assert wake(now + HOUR) == 0, "its newest session is active"
    conn.execute("UPDATE instances SET ended_at = ? WHERE instance_id = 'i-wren-2'", (now,))
    assert wake(now + HOUR) == 1, f"a cancelled later message leaves #{earlier} to be told"

    send("alex", now + 2 * HOUR)
    conn.execute("UPDATE instances SET conversation_id = 'conv-wren-new' WHERE instance_id = 'i-wren'")
    assert wake(now + 3 * HOUR) == 0, "the handle now names another conversation, not the one asked"


def test_a_silent_worker_wake_survives_a_clear_and_ends_with_a_close(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = WORKDAY_NOON
    monkeypatch.setattr("bridge.capacity.read_process_table", lambda: list[ProcessRow]())
    add_lead(conn, "alex", [])
    add_session(conn, "wren", "W-wren", "idle", now - HOUR, pid=300)
    conn.execute("INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-wren', 'TAB-alex')")

    def send(sender: str, to: str, at: int, post_type: str | None = LEAD_TO_WORKER) -> int:
        result = send_message(conn, Party(f"conv-{sender}", sender), [resolve_handle(conn, to)], "info", "words", at)
        conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (post_type, result.message_id))
        return result.message_id

    send("alex", "wren", now)
    send("wren", "alex", now + 1, post_type=None)
    conn.execute("UPDATE instances SET conversation_id = 'conv-wren-2' WHERE instance_id = 'i-wren'")
    retarget_open_messages(conn, "conv-wren", "conv-wren-2", "i-wren")
    assert send_silent_worker_wakes(conn, CONFIG, now + HOUR) == [], "the answer from before the /clear still counts"

    send("alex", "wren", now + 2 * HOUR)
    conn.execute(
        "INSERT INTO closed_workers (conversation_id, tab_name, parent_handle, resume_command, closed_at) "
        "VALUES ('conv-wren-2', 'wren', 'alex', 'claude --resume conv-wren-2', ?)",
        (now + 2 * HOUR + 10 * 60_000,),
    )
    assert send_silent_worker_wakes(conn, CONFIG, now + 3 * HOUR) == [], (
        "closing settled it; a reopen does not revive it"
    )


def test_a_host_worker_whose_tab_never_started_is_told_to_its_lead_once_after_ten_minutes(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = WORKDAY_NOON
    add_lead(conn, "alex", [])
    started = HostWorker(
        worker="g-task-ab12", name="Task", host="devbox", ssh="devbox", cwd="/Users/me/web", remote_cwd="/home/dev/web",
        remote_dir="/home/dev/.local/state/gbridge/g-task-ab12", lead="alex", parent="TAB-alex", token_sha256="x",
        created_at=now,
    )  # fmt: skip
    attached = replace(started, worker="g-other-cd34", loop_pid=4242, loop_start_ms=now)
    closed = replace(started, worker="g-closed-ef56")
    unreachable = replace(started, worker="g-far-0a1b")
    monkeypatch.setattr("bridge.capacity.list_records", lambda: [started, attached, closed, unreachable])
    states = {"g-task-ab12": "present", "g-other-cd34": "present", "g-closed-ef56": "gone", "g-far-0a1b": "unknown"}
    asked: list[str] = []

    def read_state(record: HostWorker) -> str:
        asked.append(record.worker)
        return states[record.worker]

    monkeypatch.setattr("bridge.capacity.read_session_state", read_state)

    def notices(at: int) -> list[tuple[str, str]]:
        sent = send_tabless_host_worker_notices(conn, CONFIG, at)
        return [
            (recipient.handle, str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]))
            for mid, recipient in sent
        ]

    assert notices(now + 9 * 60_000) == [], "under 10 minutes"
    assert notices(now + 11 * 60_000) == [
        (
            "alex",
            "Host worker Task on devbox has had no tab on this Mac for 11 minutes since it started. Without its tab it "
            "has no tunnel: its hooks fail and every push, merge or other guarded command it runs is refused. Open its "
            "tab with `guild worker attach g-task-ab12`, or close the worker.",
        )
    ], "only the worker whose tab never started and whose session still runs"
    assert sorted(asked) == ["g-closed-ef56", "g-far-0a1b", "g-task-ab12"]
    asked.clear()
    assert notices(now + HOUR) == [], "once per worker"
    assert asked == ["g-far-0a1b"], "a closed worker's host is not asked again; an unreachable one is"
    states["g-far-0a1b"] = "present"
    assert [handle for handle, _ in notices(now + 2 * HOUR)] == ["alex"], "told once its host answers"


def add_worker(conn: sqlite3.Connection, handle: str, lead: str, pid: int) -> Party:
    add_session(conn, handle, f"W-{handle}", "idle", 0, pid=pid)
    conn.execute(
        "INSERT INTO tab_parents (agterm_session, parent_session) VALUES (?, ?)", (f"W-{handle}", f"TAB-{lead}")
    )
    return Party(f"conv-{handle}", handle)


def send_and_wake(
    conn: sqlite3.Connection, sender: Party, to: str, fellows: bool = True, kind: str = "info"
) -> tuple[int, list[int]]:
    recipient = resolve_handle(conn, to)
    message_id = send_message(conn, sender, [recipient], kind, "production error", WORKDAY_NOON).message_id
    with (
        mock.patch("bridge.cli_board.read_tree", return_value=None),
        mock.patch("bridge.cli_board.spawn_typed_delivery") as spawn,
    ):
        print_wake_lines(conn, Config(batch_age_min=0, wake_fellow_workers=fellows), sender, message_id, [recipient])
    return message_id, [call.args[0] for call in spawn.call_args_list]


def test_mail_between_workers_of_one_lead_is_typed_into_the_idle_tab(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    add_lead(conn, "alex", [])
    wren = add_worker(conn, "wren", "alex", pid=300)
    add_worker(conn, "finch", "alex", pid=301)

    message_id, spawned = send_and_wake(conn, wren, "finch")

    assert spawned == [message_id]
    assert [m for m, _ in take_ripe_batches(conn, Config(batch_age_min=0), WORKDAY_NOON, {})] == [message_id]
    mark = conn.execute("SELECT post_type FROM messages WHERE id = ?", (message_id,)).fetchone()[0]
    assert mark == WORKER_TO_WORKER
    assert capsys.readouterr().out == "finch is a fellow worker: this is typed into its tab as soon as it is idle.\n"


def test_without_the_setting_a_fellow_worker_is_not_woken_and_the_sender_is_told(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    add_lead(conn, "alex", [])
    wren = add_worker(conn, "wren", "alex", pid=300)
    add_worker(conn, "finch", "alex", pid=301)

    assert send_and_wake(conn, wren, "finch", fellows=False)[1] == []
    assert capsys.readouterr().out == "finch reads this at its next turn; bridge does not wake it for your messages.\n"


def test_mail_to_another_leads_worker_is_not_typed_and_the_sender_is_told(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    add_lead(conn, "alex", [])
    add_lead(conn, "boris", [])
    wren = add_worker(conn, "wren", "alex", pid=300)
    add_worker(conn, "finch", "boris", pid=301)

    _, spawned = send_and_wake(conn, wren, "finch")

    assert spawned == []
    assert take_ripe_batches(conn, Config(batch_age_min=0), WORKDAY_NOON, {}) == []
    assert capsys.readouterr().out == "finch reads this at its next turn; bridge does not wake it for your messages.\n"


@pytest.mark.parametrize("lead", ["alex", "boris"])
def test_a_request_wakes_a_worker_the_sender_has_no_tie_to(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str], lead: str
) -> None:
    add_lead(conn, "alex", [])
    add_lead(conn, "boris", [])
    wren = add_worker(conn, "wren", "alex", pid=300)
    add_worker(conn, "finch", lead, pid=301)

    message_id, spawned = send_and_wake(conn, wren, "finch", fellows=False, kind="request")

    assert spawned == [message_id]
    assert [m for m, _ in take_ripe_batches(conn, Config(batch_age_min=0), WORKDAY_NOON, {})] == [message_id]
    assert capsys.readouterr().out == "finch is asked to answer: this is typed into its tab as soon as it is idle.\n"


def test_a_request_held_for_its_batch_tells_the_sender_so(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    add_lead(conn, "alex", [])
    add_lead(conn, "boris", [])
    wren = add_worker(conn, "wren", "alex", pid=300)
    add_worker(conn, "finch", "boris", pid=301)
    finch = resolve_handle(conn, "finch")
    message_id = send_message(conn, wren, [finch], "request", "which branch?", WORKDAY_NOON).message_id
    config = Config(batch_count=10, batch_age_min=5)

    with (
        mock.patch("bridge.cli_board.now_ms", return_value=WORKDAY_NOON),
        mock.patch("bridge.cli_board.spawn_typed_delivery") as spawn,
    ):
        print_wake_lines(conn, config, wren, message_id, [finch])

    assert not spawn.called
    assert capsys.readouterr().out == "finch gets this with its next batch (10 waiting or 5 min).\n"


def test_the_lead_hears_once_of_mail_waiting_in_its_idle_workers_tab(conn: sqlite3.Connection) -> None:
    minute = 60_000
    now = WORKDAY_NOON
    add_lead(conn, "alex", [])
    add_worker(conn, "finch", "alex", pid=301)

    def send(at: int, post_type: str | None = None) -> int:
        to = [resolve_handle(conn, "finch")]
        message_id = send_message(conn, Party("conv-other", "wren"), to, "info", "words", at).message_id
        conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (post_type, message_id))
        return message_id

    def notices(at: int) -> list[str]:
        sent = send_waiting_mail_notices(conn, CONFIG, at)
        return [str(conn.execute("SELECT body FROM messages WHERE id = ?", (mid,)).fetchone()[0]) for mid, _ in sent]

    send(now - 60 * minute, NEXT_TURN)
    board_post = send(now - 60 * minute)
    conn.execute("UPDATE messages SET board = 1 WHERE id = ?", (board_post,))
    oldest = send(now)
    send(now + minute)
    assert notices(now + 29 * minute) == [], "under 30 minutes"
    conn.execute("UPDATE instances SET status = 'active' WHERE surface = 'finch'")
    assert notices(now + 31 * minute) == [], "a busy worker has a next hook"
    conn.execute(
        "UPDATE instances SET status = 'idle', last_activity_at = ? WHERE surface = 'finch'", (now + 20 * minute,)
    )
    assert notices(now + 31 * minute) == [], "idle under 15 minutes"
    assert notices(now + 40 * minute) == [
        f"finch is idle and has not read 2 message(s) sent to it; the oldest is #{oldest} from wren, 40m old. "
        '`bridge send finch "…"` wakes it.'
    ]
    assert notices(now + 3 * HOUR) == [], "once per oldest waiting message"
