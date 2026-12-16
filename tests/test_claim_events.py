import json
import os
import signal
import sqlite3
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_board import Pair
from test_capacity import add_lead, add_session
from test_reviews import CONFIG, make_pr

from bridge.board import Party
from bridge.claims import HOTSPOT_WINDOW_MS, Holder, load_hotspots, record_claim_event
from bridge.db import connect, transaction
from bridge.gitinfo import RepoFacts
from bridge.guard import HostCheckout, make_host_repo_reader
from bridge.guildview import map_db_to_guild
from bridge.hooks import handle_pre_tool_use
from bridge.reviews import store_open_prs

NOW = 1_800_000_000_000
FACTS = RepoFacts("/w/app", "dev/x", {"origin": "Org/app"})


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[sqlite3.Connection]:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    checkout = tmp_path / "app"
    checkout.mkdir()
    for args in (["init", "-q", "-b", "dev/x"], ["remote", "add", "origin", "https://github.com/Org/app.git"]):
        subprocess.run(["git", *args], cwd=checkout, check=True)
    monkeypatch.setenv("CHECKOUT", str(checkout))
    c = connect(tmp_path / "bridge.db")
    with transaction(c):
        add_lead(c, "anna", [])
        add_lead(c, "bert", [])
        add_worker(c, "w1", "anna")
        add_worker(c, "w2", "bert")
        add_session(c, "solo", "TAB-solo", "idle", 0, pid=990)
        store_open_prs(c, [make_pr()], 500)
    yield c
    c.close()


def add_worker(conn: sqlite3.Connection, handle: str, lead: str) -> None:
    add_session(conn, handle, f"TAB-{handle}", "active", 0, pid=900 + len(handle))
    conn.execute(
        "INSERT INTO tab_parents (agterm_session, parent_session) VALUES (?, ?)", (f"TAB-{handle}", f"TAB-{lead}")
    )


def holder(handle: str) -> Holder:
    return Holder("env:staging", None, handle, f"conv-{handle}", None, 0, 0, True)


def collide(conn: sqlite3.Connection, asker: str, held_by: str, resource: str = "env:staging", at: int = NOW) -> None:
    with transaction(conn):
        record_claim_event(conn, "refused", resource, Party(f"conv-{asker}", asker), holder(held_by), at)


def claim(conn: sqlite3.Connection, handle: str, resource: str = "pr:org/app#7", alias: str | None = None) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO claims (resource, alias, token, holder_conversation, holder_handle, acquired_at, renewed_at, "
            "expires_at) VALUES (?, ?, 't', ?, ?, 0, 0, ?)",
            (resource, alias, f"conv-{handle}", handle, NOW * 2),
        )


def guard(conn: sqlite3.Connection, handle: str, command: str, host: bool = False) -> str:
    cwd = "/w/app" if host else os.environ["CHECKOUT"]
    payload: dict[str, object] = {
        "session_id": f"conv-{handle}", "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command},
    }  # fmt: skip
    reader = make_host_repo_reader([HostCheckout("/w/app", FACTS, "/w/app")], ("/w",), "/home/dev") if host else None
    output = handle_pre_tool_use(conn, payload, CONFIG, reader)
    if not output:
        return ""
    decision: dict[str, Any] = json.loads(output)["hookSpecificOutput"]
    assert "permissionDecision" not in decision, decision
    return str(decision["additionalContext"])


def test_a_refused_and_a_forced_claim_are_recorded_with_both_sides_and_a_dead_holders_takeover_is_not(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    pair = Pair(bridge_env, spawn_process)
    bridge_env.cli("claim", "env:staging", pid=pair.a)
    assert bridge_env.cli("claim", "env:STAGING", pid=pair.b).returncode == 3
    assert bridge_env.cli("claim", "env:staging", "--force", pid=pair.b).returncode == 0
    os.kill(pair.b, signal.SIGKILL)
    os.waitpid(pair.b, 0)
    bridge_env.cli("sessions")
    assert bridge_env.cli("claim", "env:staging", pid=pair.a).stdout.startswith("taken over")

    with bridge_env.connect() as db:
        rows = [
            tuple(r)
            for r in db.execute(
                "SELECT kind, resource, conversation_id, handle, holder_conversation, holder_handle FROM claim_events "
                "ORDER BY id"
            )
        ]
    assert rows == [
        ("refused", "env:staging", "conv-b", "b", "conv-a", "a"),
        ("forced", "env:staging", "conv-b", "b", "conv-a", "a"),
    ]


def test_hotspots_count_last_weeks_collisions_by_resource_and_by_lead_pair_a_worker_as_its_lead(
    conn: sqlite3.Connection,
) -> None:
    collide(conn, "w1", "bert")
    collide(conn, "anna", "w2")
    collide(conn, "bert", "anna", resource="pr:org/app#7")
    collide(conn, "solo", "w1", resource="pr:org/app#7")
    collide(conn, "w1", "anna", resource="pr:org/app#7")
    collide(conn, "w1", "bert", at=NOW - HOTSPOT_WINDOW_MS - 1)
    with transaction(conn):
        record_claim_event(conn, "nudged", "env:staging", Party("conv-w1", "w1"), None, NOW)

    hotspots = load_hotspots(conn, NOW, lambda _conversation: True)

    assert hotspots.resources == [("pr:org/app#7", 3), ("env:staging", 2)]
    assert hotspots.pairs == [("anna", "bert", 3), ("anna", "anna", 1), ("anna", "solo", 1)]


def test_the_dashboard_shows_hotspots_with_lead_names_and_nothing_when_there_were_no_collisions(
    conn: sqlite3.Connection,
) -> None:
    def hotspots_shown() -> Any:
        return map_db_to_guild(conn, CONFIG, NOW, lambda ref: f"https://x/{ref}")["hotspots"]

    assert hotspots_shown() == {"resources": [], "pairs": []}
    collide(conn, "w1", "bert", resource="pr:org/app#7")

    hotspots = hotspots_shown()

    assert hotspots["pairs"] == [{"a": "Anna", "b": "Bert", "count": 1}]
    assert [(r["resource"], r["label"], r["count"]) for r in hotspots["resources"]] == [("pr:org/app#7", "app#7", 1)]


def test_hotspots_leave_out_a_collision_with_a_locked_session(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("UPDATE surfaces SET tab_name = '🔒 private' WHERE handle = 'solo'")
        conn.execute(
            "INSERT INTO conversations (conversation_id, instance_id, first_seen_at, last_seen_at) "
            "VALUES ('conv-solo', 'i-solo', 0, 0)"
        )
    collide(conn, "solo", "anna", resource="path:/private/plan")
    collide(conn, "w1", "bert")
    hotspots: Any = map_db_to_guild(conn, CONFIG, NOW, lambda ref: "")["hotspots"]

    assert [r["resource"] for r in hotspots["resources"]] == ["env:staging"]
    assert hotspots["pairs"] == [{"a": "Anna", "b": "Bert", "count": 1}]
