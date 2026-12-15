import io
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess, wait_for
from test_leads import Team

from bridge import db, gbridge, hooks
from bridge.config import Config, load_config
from bridge.hooks import handle_hook
from bridge.procinfo import process_age_us, process_start_ms
from bridge.registry import add_refs, take_focus_nudge
from bridge.start_context import (
    PendingStart,
    finish_taken_start,
    has_pending_start,
    put_back_taken_start,
    take_pending_start,
    write_pending_start,
)


def test_turn_lifecycle_updates_registry(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    repo = _github_repo(bridge_env.root / "repo", "dev/abc-42-thing")
    bridge_env.write_session_file(pid, "conv-1")
    agterm = {"AGTERM_PANE_ID": "PANE-1", "AGTERM_WORKSPACE_ID": "WS-1"}
    base = {"session_id": "conv-1", "cwd": str(repo), "transcript_path": "/t/conv-1.jsonl"}

    started = bridge_env.hook("SessionStart", {**base, "source": "startup"}, pid, agterm)
    prompt = bridge_env.hook("UserPromptSubmit", {**base, "prompt": "look at ABC-7 and PR #31"}, pid, agterm)
    with bridge_env.connect() as conn:
        mid_turn = conn.execute("SELECT status FROM instances").fetchone()["status"]
    stop = bridge_env.hook("Stop", {**base, "last_assistant_message": "Done; opened acme/web#1900."}, pid, agterm)

    assert [r.returncode for r in (started, prompt, stop)] == [0, 0, 0]
    assert (started.stdout, prompt.stdout, stop.stdout) == ("", "", "")
    assert mid_turn == "active"
    with bridge_env.connect() as conn:
        instance = conn.execute("SELECT * FROM instances").fetchone()
        conversation = conn.execute("SELECT * FROM conversations").fetchone()
        refs = {(r["ref"], r["source"]) for r in conn.execute("SELECT ref, source FROM refs")}
        surface = conn.execute("SELECT * FROM surfaces").fetchone()
    assert instance["instance_id"] == f"{pid}@{process_start_ms(pid)}"
    assert (instance["status"], instance["branch"], instance["repo"]) == (
        "idle",
        "dev/abc-42-thing",
        "acme/web",
    )
    assert (instance["surface"], instance["kind"], instance["peer_name"]) == (
        "PANE-1",
        "interactive",
        f"peer-{pid}",
    )
    assert (conversation["start_source"], conversation["turns"]) == ("startup", 1)
    assert conversation["last_prompt"] == "look at ABC-7 and PR #31"
    assert conversation["last_reply"] == "Done; opened acme/web#1900."
    assert refs == {
        ("issue:ABC-7", "prompt"),
        ("pr:acme/web#31", "prompt"),
        ("issue:ABC-42", "branch"),
        ("pr:acme/web#1900", "reply"),
    }
    assert (surface["surface"], surface["agterm_workspace"]) == ("PANE-1", "WS-1")
    assert not (bridge_env.state_dir / "errors.log").exists()


def test_focus_nudge_after_min_turns_then_throttled(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    payload = {"session_id": "conv-n", "cwd": str(bridge_env.root), "prompt": "hi"}

    outputs = [bridge_env.hook("UserPromptSubmit", payload, pid).stdout for _ in range(3)]

    assert outputs[0] == ""
    context = json.loads(outputs[1])["hookSpecificOutput"]
    assert context["hookEventName"] == "UserPromptSubmit"
    assert "focus line is not set" in context["additionalContext"]
    assert outputs[2] == ""
    assert bridge_env.cli("focus", "bridge phase 1", pid=pid).returncode == 0
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT focus FROM conversations").fetchone()["focus"] == "bridge phase 1"


def test_a_lead_woken_by_mail_or_a_task_notification_is_nudged_about_a_stale_focus(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    pid = spawn_process()
    typed = {"session_id": "conv-l", "cwd": str(bridge_env.root), "prompt": "start"}
    bridge_env.hook("UserPromptSubmit", typed, pid)
    old = int(time.time() * 1000) - 7 * 3_600_000
    with bridge_env.connect() as conn:
        conn.execute("UPDATE conversations SET focus = 'yesterday', focus_at = ?", (old,))
        conn.execute("INSERT INTO surfaces (surface, handle, updated_at) VALUES ('PANE-L', 'ana', 0)")
        conn.execute("UPDATE instances SET surface = 'PANE-L'")
    harness = {**typed, "prompt": "<task-notification>\n<summary>bridge mail</summary>\n</task-notification>"}

    as_tab = bridge_env.hook("UserPromptSubmit", harness, pid).stdout
    with bridge_env.connect() as conn:
        conn.execute(
            "INSERT INTO leads (name, display_name, scope, linear_refs, tint, surface, created_at, domains)"
            " VALUES ('ana', 'Ana', 'scope', '[]', 'blue', 'PANE-L', 0, '[]')"
        )
    as_lead = bridge_env.hook("UserPromptSubmit", harness, pid).stdout
    again = bridge_env.hook("UserPromptSubmit", harness, pid).stdout

    assert as_tab == "", "a tab that is not a lead is nudged on typed prompts only"
    assert 'focus line is 7.0h old: "yesterday"' in json.loads(as_lead)["hookSpecificOutput"]["additionalContext"]
    assert again == ""


def test_a_leads_half_hour_old_focus_is_nudged_once_its_last_turns_name_refs_it_does_not(
    bridge_env: BridgeEnv,
) -> None:
    now = 2_000_000_000_000
    focus_at = now - 31 * 60_000
    with bridge_env.connect() as conn:
        conn.execute(
            "INSERT INTO conversations (conversation_id, focus, focus_at, turns, first_seen_at, last_seen_at) "
            "VALUES ('c', 'reviewing web#12 and ACME-3', ?, 9, 0, 0)",
            (focus_at,),
        )
        add_refs(conn, "c", ["pr:acme/web#2071"], "prompt", focus_at - 1)
        add_refs(conn, "c", ["pr:acme/web#12", "issue:acme-3"], "prompt", now)
        add_refs(conn, "c", ["issue:ACME-5"], "reply", focus_at - 1)
        add_refs(conn, "c", ["issue:ACME-5"], "branch", now)
        named_only = take_focus_nudge(conn, "c", now, lead=True)
        add_refs(conn, "c", ["issue:ACME-77"], "branch", focus_at - 1)
        add_refs(conn, "c", ["issue:ACME-77"], "reply", now - 1)
        spoken = take_focus_nudge(conn, "c", now, lead=True)
        conn.execute("UPDATE conversations SET focus_nudged_at = NULL")
        add_refs(conn, "c", ["pr:acme/web#120"], "reply", now)
        not_a_lead = take_focus_nudge(conn, "c", now, lead=False)
        nudge = take_focus_nudge(conn, "c", now, lead=True)
        again = take_focus_nudge(conn, "c", now + 60_000, lead=True)

    assert (named_only, not_a_lead, again) == (None, None, None)
    assert spoken is not None and "were about ACME-77." in spoken, "first seen on an old branch, said since"
    assert nudge is not None
    assert 'is 31 min old: "reviewing web#12 and ACME-3", and your last turns were about acme/web#120, ACME-77.' in (
        nudge
    )


def test_a_focus_on_a_longer_issue_key_does_not_name_a_shorter_one(bridge_env: BridgeEnv) -> None:
    now = 2_000_000_000_000
    with bridge_env.connect() as conn:
        conn.execute(
            "INSERT INTO conversations (conversation_id, focus, focus_at, turns, first_seen_at, last_seen_at) "
            "VALUES ('c', 'reviewing ACME-50', ?, 9, 0, 0)",
            (now - 31 * 60_000,),
        )
        add_refs(conn, "c", ["issue:ACME-50"], "prompt", now)
        named = take_focus_nudge(conn, "c", now, lead=True)
        add_refs(conn, "c", ["issue:acme-5"], "reply", now)
        nudge = take_focus_nudge(conn, "c", now, lead=True)

    assert named is None
    assert nudge is not None and "were about acme-5." in nudge


def test_only_a_lead_hears_of_refs_its_half_hour_old_focus_leaves_out(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    for pid in (team.a, team.b):
        assert bridge_env.cli("focus", "export PROJ-8", pid=pid).returncode == 0
    with bridge_env.connect() as conn:
        conn.execute("UPDATE conversations SET focus_at = focus_at - 31 * 60000, turns = 5")

    told = {
        conv: team.prompt(pid, conv, "check acme/web#555") for pid, conv in ((team.a, "conv-a"), (team.b, "conv-b"))
    }

    assert "your last turns were about acme/web#555" in told["conv-a"]
    assert "focus line" not in told["conv-b"]


def test_out_of_order_event_does_not_regress_status(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    config = load_config()
    env = {"CLAUDE_PID": str(pid)}
    payload: dict[str, object] = {"session_id": "conv-o", "cwd": str(bridge_env.root)}
    now = time.time_ns()
    with bridge_env.connect() as conn:
        handle_hook(conn, "UserPromptSubmit", {**payload, "prompt": "x"}, env, config, now)
        handle_hook(conn, "Stop", payload, env, config, now - 1_000_000)
        status = conn.execute("SELECT status FROM instances").fetchone()["status"]
    assert status == "active"


def test_session_end_on_clear_keeps_instance_live(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    cwd = str(bridge_env.root)
    bridge_env.hook("SessionStart", {"session_id": "conv-a", "cwd": cwd, "source": "startup"}, pid)
    bridge_env.hook("SessionEnd", {"session_id": "conv-a", "cwd": cwd, "reason": "clear"}, pid)
    bridge_env.hook("SessionStart", {"session_id": "conv-b", "cwd": cwd, "source": "clear"}, pid)
    with bridge_env.connect() as conn:
        live = conn.execute("SELECT conversation_id, ended_at FROM instances").fetchone()
    bridge_env.hook("SessionEnd", {"session_id": "conv-b", "cwd": cwd, "reason": "prompt_input_exit"}, pid)
    with bridge_env.connect() as conn:
        ended = conn.execute("SELECT status, ended_at FROM instances").fetchone()
        conversations = [r[0] for r in conn.execute("SELECT conversation_id FROM conversations ORDER BY 1")]
    assert (live["conversation_id"], live["ended_at"]) == ("conv-b", None)
    assert ended["status"] == "ended" and ended["ended_at"] is not None
    assert conversations == ["conv-a", "conv-b"]


def test_hook_fails_open(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    no_pid = bridge_env.hook("UserPromptSubmit", {"session_id": "x", "prompt": "hi"}, None)
    env = {**bridge_env.env, "CLAUDE_PID": str(spawn_process())}
    garbage = subprocess.run(
        [str(VENV_BIN / "bridge-hook"), "UserPromptSubmit"],
        input="not json",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (no_pid.returncode, no_pid.stdout, no_pid.stderr) == (0, "", "")
    assert (garbage.returncode, garbage.stdout, garbage.stderr) == (0, "", "")
    assert "JSONDecodeError" in (bridge_env.state_dir / "errors.log").read_text()


def test_session_start_pins_restore_command(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9", "AGTERM_SOCKET": "/tmp/s.sock"}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", env=agterm)
    bridge_env.write_session_file(pid, "conv-p")

    result = bridge_env.hook("SessionStart", {"session_id": "conv-p", "source": "startup"}, pid, agterm)

    assert result.returncode == 0
    told = f"session restore {sys.executable} --resume conv-p --target TAB-1 --pane-id PANE-9 --socket /tmp/s.sock\n"
    # The pin runs detached: on a loaded host the stub may exist before its line is written.
    assert wait_for(lambda: bridge_env.stub_log.exists() and bridge_env.stub_log.read_text() == told, 15)
    with bridge_env.connect() as conn:
        assert wait_for(
            lambda: (
                conn.execute("SELECT restore_command FROM instances").fetchone()[0]
                == f"{sys.executable} --resume conv-p"
            ),
            15,
        )


def test_non_interactive_session_is_not_pinned(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    pid = spawn_process("/bin/sleep", "300", env=agterm)
    bridge_env.write_session_file(pid, "conv-q", kind="print")

    bridge_env.hook("SessionStart", {"session_id": "conv-q", "source": "startup"}, pid, agterm)

    assert not wait_for(lambda: bridge_env.stub_log.exists(), timeout_s=1.5)


def test_concurrent_hooks_from_many_sessions(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pids = [spawn_process() for _ in range(15)]

    def turn(pid: int) -> list[int]:
        payload = {"session_id": f"conv-{pid}", "cwd": str(bridge_env.root), "prompt": "ABC-1"}
        codes: list[int] = []
        for _ in range(4):
            codes.append(bridge_env.hook("UserPromptSubmit", payload, pid).returncode)
            codes.append(bridge_env.hook("Stop", {**payload, "last_assistant_message": "ok"}, pid).returncode)
        return codes

    with ThreadPoolExecutor(max_workers=15) as pool:
        codes = [c for result in pool.map(turn, pids) for c in result]

    assert set(codes) == {0}
    with bridge_env.connect() as conn:
        runs = conn.execute("SELECT count(*) FROM hook_runs").fetchone()[0]
        turns = [r[0] for r in conn.execute("SELECT turns FROM conversations")]
    errors = bridge_env.state_dir / "errors.log"
    assert not errors.exists(), errors.read_text()
    assert runs == 15 * 8
    assert turns == [4] * 15


def test_hook_latency(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    load, cpus = os.getloadavg()[0], os.cpu_count() or 1
    if load > cpus:
        pytest.skip(f"load {load:.0f} on {cpus} CPUs: the timing would measure the machine, not the hook")
    pid = spawn_process()
    payload = {"session_id": "conv-l", "cwd": str(bridge_env.root), "prompt": "ABC-1 PR #12"}
    bridge_env.hook("SessionStart", {**payload, "source": "startup"}, pid)
    wall: list[float] = []
    for _ in range(30):
        started = time.perf_counter()
        bridge_env.hook("UserPromptSubmit", payload, pid)
        wall.append((time.perf_counter() - started) * 1000)
    with bridge_env.connect() as conn:
        rows = conn.execute("SELECT duration_us FROM hook_runs WHERE event = 'UserPromptSubmit'")
        in_process = [r[0] / 1000 for r in rows]
    print(f"hook wall p50={statistics.median(wall):.1f}ms, in-process p50={statistics.median(in_process):.1f}ms")
    # Recorded durations run from process start, so they include interpreter start-up and lock waits. The worker host's
    # CPU imports bridge.hooks in about twice the Mac's time, 93 ms against 45.
    assert statistics.median(in_process) < (100 if sys.platform == "darwin" else 150)


def test_process_age_is_the_time_since_it_started() -> None:
    before_spawn = time.perf_counter()
    proc = subprocess.Popen(["sleep", "5"])
    after_spawn = time.perf_counter()
    try:
        time.sleep(0.2)
        before_read = time.perf_counter()
        age_ms = (process_age_us(proc.pid) or 0) / 1000
        after_read = time.perf_counter()
    finally:
        proc.kill()
        proc.wait()
    # Linux counts a start in 10 ms ticks; an age read against /proc/stat's btime was tens of ms or more too long.
    assert (before_read - after_spawn) * 1000 - 1 <= age_ms <= (after_read - before_spawn) * 1000 + 11


def test_hook_start_loads_no_module_only_other_paths_use() -> None:
    # Each of these once reached every hook's start through a single import line, adding milliseconds to each prompt.
    only_on_their_paths = {
        "bridge.title_guard", "bridge.reviews", "bridge.review_github", "bridge.backport", "bridge.shadow_filter",
        "bridge.classifier", "bridge.pages", "bridge.pins", "bridge.dream", "bridge.rewake", "urllib.request",
    }  # fmt: skip
    code = "import sys, bridge.hooks; print(' '.join(sys.modules))"
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert only_on_their_paths.isdisjoint(loaded)


def test_the_guards_late_modules_load_no_page_or_pin_module() -> None:
    # Every PreToolUse loads them; the Artifact check needs only the tool's name.
    code = "import sys, bridge.hooks as h; h.import_modules(h.GUARD_LATE_MODULES); print(' '.join(sys.modules))"
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert {"bridge.artifacts", "bridge.pages", "bridge.pins"}.isdisjoint(loaded)


def _github_repo(path: Path, branch: str) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=path, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/web.git"], cwd=path, check=True)
    return path


def test_nested_claude_neither_pins_nor_claims_the_tab(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    nested_env = {**agterm, "CLAUDECODE": "1", "CLAUDE_PID": "1"}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", env=nested_env)
    bridge_env.write_session_file(pid, "conv-nested")

    bridge_env.hook("SessionStart", {"session_id": "conv-nested", "source": "startup"}, pid, agterm)

    assert not wait_for(lambda: bridge_env.stub_log.exists(), timeout_s=1.5)
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT surface FROM instances").fetchone()["surface"] is None


def test_a_print_mode_claude_with_the_tab_ids_but_no_agent_marks_does_not_claim_the_tab(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", "-p", "say ok", env=agterm)
    bridge_env.write_session_file(pid, "conv-print")

    bridge_env.hook("SessionStart", {"session_id": "conv-print", "source": "startup"}, pid, agterm)

    with bridge_env.connect() as conn:
        assert conn.execute("SELECT surface FROM instances").fetchone()["surface"] is None


def test_older_event_cannot_reattach_previous_conversation(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    config = load_config()
    env = {"CLAUDE_PID": str(pid)}
    now = time.time_ns()
    with bridge_env.connect() as conn:
        handle_hook(conn, "UserPromptSubmit", {"session_id": "old", "prompt": "x", "prompt_id": "p1"}, env, config, now)
        handle_hook(conn, "SessionStart", {"session_id": "new", "source": "clear"}, env, config, now + 2_000_000)
        handle_hook(conn, "Stop", {"session_id": "old", "last_assistant_message": "late"}, env, config, now + 1_000_000)
        handle_hook(conn, "SessionEnd", {"session_id": "old", "reason": "other"}, env, config, now + 1_500_000)
        instance = conn.execute("SELECT conversation_id, status, ended_at FROM instances").fetchone()
        old_reply = conn.execute("SELECT last_reply FROM conversations WHERE conversation_id = 'old'").fetchone()[0]
    assert (instance["conversation_id"], instance["status"], instance["ended_at"]) == ("new", "idle", None)
    assert old_reply == "late"


def test_duplicate_prompt_counts_once(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    payload = {"session_id": "conv-d", "cwd": str(bridge_env.root), "prompt": "same", "prompt_id": "p-1"}
    bridge_env.hook("UserPromptSubmit", payload, pid)
    bridge_env.hook("UserPromptSubmit", payload, pid)
    bridge_env.hook("UserPromptSubmit", {**payload, "prompt_id": "p-2"}, pid)
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT turns FROM conversations").fetchone()[0] == 2


def test_compaction_keeps_working_session_active(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    base = {"session_id": "conv-c", "cwd": str(bridge_env.root)}
    bridge_env.hook("UserPromptSubmit", {**base, "prompt": "long task", "prompt_id": "p"}, pid)
    bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid)
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT status FROM instances").fetchone()[0] == "active"


def test_fork_pins_restore_command(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", env=agterm)
    bridge_env.write_session_file(pid, "forked")

    bridge_env.hook("SessionStart", {"session_id": "forked", "source": "fork"}, pid, agterm)

    assert wait_for(lambda: bridge_env.stub_log.exists())
    assert "--resume forked" in bridge_env.stub_log.read_text()


def test_superseded_pin_job_does_nothing(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    agterm = {"AGTERM_SESSION_ID": "TAB-1", "AGTERM_PANE_ID": "PANE-9"}
    pid = spawn_process(sys.executable, "-c", "import time; time.sleep(300)", env=agterm)
    bridge_env.write_session_file(pid, "second")
    bridge_env.hook("UserPromptSubmit", {"session_id": "second", "prompt": "x"}, pid)
    instance_id = f"{pid}@{process_start_ms(pid)}"

    stale = bridge_env.cli("_pin-restore", instance_id, "first")

    assert stale.returncode == 0
    assert not bridge_env.stub_log.exists()


def test_hook_gives_up_quickly_when_database_is_locked(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    payload = {"session_id": "conv-lock", "cwd": str(bridge_env.root), "prompt": "x"}
    bridge_env.hook("UserPromptSubmit", payload, pid)
    blocker = bridge_env.connect()
    blocker.execute("BEGIN IMMEDIATE")
    try:
        started = time.perf_counter()
        result = bridge_env.hook("UserPromptSubmit", {**payload, "prompt_id": "p2"}, pid)
        elapsed_ms = (time.perf_counter() - started) * 1000
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert (result.returncode, result.stdout) == (0, "")
    assert elapsed_ms < 3000
    assert "database is locked" in (bridge_env.state_dir / "errors.log").read_text()


def test_hook_outlasts_a_lock_held_past_its_first_wait(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    pid = spawn_process()
    env = {"CLAUDE_PID": str(pid)}
    payload: dict[str, object] = {"session_id": "conv-lock", "cwd": str(bridge_env.root), "prompt": "x"}
    conn = db.connect(bridge_env.db, db.HOOK_BUSY_TIMEOUT_MS)
    handle_hook(conn, "UserPromptSubmit", payload, env, load_config(), time.time_ns())
    locked = threading.Event()
    first_begin = threading.Event()
    conn.set_trace_callback(lambda sql: first_begin.set() if sql == "BEGIN IMMEDIATE" else None)

    def hold_lock() -> None:
        blocker = bridge_env.connect()
        blocker.execute("BEGIN IMMEDIATE")
        locked.set()
        first_begin.wait(10)
        # Released after the hook's first wait has run out, as by a holder starved of CPU.
        time.sleep(db.HOOK_BUSY_TIMEOUT_MS / 1000 * 2)
        blocker.execute("ROLLBACK")
        blocker.close()

    blocker = threading.Thread(target=hold_lock)
    blocker.start()
    locked.wait()
    second: dict[str, object] = {**payload, "prompt": "second", "prompt_id": "p2"}
    handle_hook(conn, "UserPromptSubmit", second, env, load_config(), time.time_ns())
    blocker.join()
    assert conn.execute("SELECT last_prompt FROM conversations").fetchone()[0] == "second"
    conn.close()
    assert "db lock retried" in (bridge_env.state_dir / "slow.log").read_text()
    assert not (bridge_env.state_dir / "errors.log").exists()


def test_a_lock_held_too_long_is_logged_with_its_caller(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    conn = bridge_env.connect()
    monkeypatch.setattr(db, "SLOW_HOLD_MS", 1000)
    clock = iter([0.0, 1.0, 1.5, 1.5])
    monkeypatch.setattr(db.time, "monotonic", lambda: next(clock))
    with db.transaction(conn):
        pass
    assert not (bridge_env.state_dir / "slow.log").exists()
    clock = iter([0.0, 0.0, 1.0, 1.0])
    with db.transaction(conn):
        pass
    monkeypatch.undo()
    conn.close()
    assert not (bridge_env.state_dir / "errors.log").exists()
    logged = (bridge_env.state_dir / "slow.log").read_text()
    assert "db lock\n" in logged and "test_hooks.py" in logged and "test_a_lock_held_too_long" in logged


def test_stale_and_replayed_events(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    config = load_config()
    env = {"CLAUDE_PID": str(pid)}

    def hook(conn: sqlite3.Connection, event: str, t: int, conv: str = "c", **payload: object) -> None:
        handle_hook(conn, event, {"session_id": conv, **payload}, env, config, BASE_NS + t * 1_000_000)

    def instance(conn: sqlite3.Connection) -> sqlite3.Row:
        return conn.execute("SELECT conversation_id, status, ended_at FROM instances").fetchone()

    with bridge_env.connect() as conn:
        hook(conn, "SessionStart", 10, source="startup")
        hook(conn, "SessionEnd", 30, reason="prompt_input_exit")
        hook(conn, "SessionStart", 20, source="resume")
        assert instance(conn)["ended_at"] is not None, "a stale start must not revive an ended session"

    bridge_env.db.unlink()
    with bridge_env.connect() as conn:
        hook(conn, "SessionStart", 10, conv="old", source="startup")
        hook(conn, "SessionStart", 30, conv="new", source="clear")
        hook(conn, "Stop", 40, conv="old", last_assistant_message="late")
        assert tuple(instance(conn))[:2] == ("new", "idle"), "a late Stop of the old conversation must not reattach it"

    bridge_env.db.unlink()
    with bridge_env.connect() as conn:
        hook(conn, "UserPromptSubmit", 10, prompt_id="p1", prompt="first")
        hook(conn, "UserPromptSubmit", 30, prompt_id="p2", prompt="second")
        hook(conn, "Stop", 35)
        hook(conn, "UserPromptSubmit", 40, prompt_id="p1", prompt="first")
        turns, last_prompt = conn.execute("SELECT turns, last_prompt FROM conversations").fetchone()
        assert (turns, last_prompt, instance(conn)["status"]) == (2, "second", "idle")


def test_replayed_prompt_and_late_end_keep_new_conversation(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    config = load_config()
    env = {"CLAUDE_PID": str(pid)}

    def hook(conn: sqlite3.Connection, event: str, t: int, conv: str, **payload: object) -> None:
        handle_hook(conn, event, {"session_id": conv, **payload}, env, config, BASE_NS + t * 1_000_000)

    with bridge_env.connect() as conn:
        hook(conn, "UserPromptSubmit", 10, "old", prompt_id="p1", prompt="x")
        hook(conn, "SessionStart", 20, "new", source="clear")
        hook(conn, "UserPromptSubmit", 30, "old", prompt_id="p1", prompt="x")
        hook(conn, "SessionEnd", 40, "old", reason="other")
        row = conn.execute("SELECT conversation_id, ended_at FROM instances").fetchone()
    assert (row["conversation_id"], row["ended_at"]) == ("new", None)


BASE_NS = time.time_ns()


def test_a_taken_start_marker_never_replaces_a_newer_one_and_a_dead_takers_comes_back(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    write_pending_start("conv-m", PendingStart("compact", 1, True, []))
    first = take_pending_start("conv-m")
    write_pending_start("conv-m", PendingStart("compact", 2, True, []))
    assert first is not None
    put_back_taken_start("conv-m", first)
    newest = take_pending_start("conv-m")
    assert newest is not None and newest.pending.at_ms == 2, "the rollback did not bring the older start back"
    finish_taken_start(newest)
    assert not has_pending_start("conv-m")

    write_pending_start("conv-m", PendingStart("resume", 3, False, []))
    taken = take_pending_start("conv-m")
    assert taken is not None
    dead = spawn_process()
    os.kill(dead, 9)
    os.waitpid(dead, 0)
    orphan = taken.path.with_name(f"conv-m.json.taken-{dead}-1")
    taken.path.rename(orphan)
    assert has_pending_start("conv-m"), "a start whose taker was killed before commit is still pending"
    again = take_pending_start("conv-m")
    assert again is not None and again.pending.source == "resume"


@pytest.mark.parametrize("connect", ["Mock()", "Mock(side_effect=sqlite3.OperationalError('database is locked'))"])
def test_a_guard_module_hidden_for_a_moment_by_a_reinstall_is_waited_for_not_passed(
    tmp_path: Path, connect: str
) -> None:
    code = """
import sqlite3
import io, json, sys
from unittest.mock import Mock, patch
import bridge.hooks as hooks
from bridge.config import Config

class MissingOnce:
    attempts = 0
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "bridge.title_guard":
            self.attempts += 1
            if self.attempts == 1:
                raise ModuleNotFoundError("hidden by a reinstall", name=fullname)
        return None

sys.meta_path.insert(0, MissingOnce())
payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "pkill python"}})
with patch.object(hooks, "load_config", return_value=Config()), patch.object(hooks, "connect", CONNECT), \\
        patch.object(hooks, "db_path", return_value=":memory:"), patch.object(sys, "stdin", io.StringIO(payload)), \\
        patch.object(sys, "stdout", io.StringIO()) as out:
    hooks.run_hook("PreToolUse")
print(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], file=sys.stderr)
"""
    done = subprocess.run(
        [sys.executable, "-c", code.replace("CONNECT", connect)], capture_output=True, text=True, check=True
    )
    assert done.stderr.strip().splitlines()[-1] == "deny"


_LOGINS_OPEN = "<!-- sandbox-logins -->"
_LOGINS_CLOSE = "<!-- /sandbox-logins -->"


def _bash_payload(stdout: str, stderr: str = "") -> dict[str, object]:
    response = {"stdout": stdout, "stderr": stderr, "interrupted": False, "isImage": False}
    return {"tool_name": "Bash", "tool_input": {"command": "gh pr view 1 --comments"}, "tool_response": response}


def _hide_sandbox_logins(payload: dict[str, object], output: str) -> str:
    return gbridge.hide_sandbox_logins(payload, output, Mock())


def _read_updated_output(reply: str) -> dict[str, object]:
    return json.loads(reply)["hookSpecificOutput"]["updatedToolOutput"]


def test_a_sandbox_logins_block_is_hidden_from_a_bash_result() -> None:
    body = f"Sandbox Ready\n{_LOGINS_OPEN}\nadmin@example.test / hunter2-invented\n{_LOGINS_CLOSE}\nbye\n"
    updated = _read_updated_output(_hide_sandbox_logins(_bash_payload(body), ""))
    assert updated == {
        "stdout": f"Sandbox Ready\n{gbridge.SANDBOX_LOGINS_HIDDEN}\nbye\n",
        "stderr": "",
        "interrupted": False,
        "isImage": False,
    }


def test_two_sandbox_logins_blocks_are_both_hidden() -> None:
    block = f"{_LOGINS_OPEN}\nuser / pw-one-invented\n{_LOGINS_CLOSE}"
    other = f"{_LOGINS_OPEN}\nuser / pw-two-invented\n{_LOGINS_CLOSE}"
    updated = _read_updated_output(_hide_sandbox_logins(_bash_payload(f"a\n{block}\nb\n{other}\nc"), ""))
    assert updated["stdout"] == f"a\n{gbridge.SANDBOX_LOGINS_HIDDEN}\nb\n{gbridge.SANDBOX_LOGINS_HIDDEN}\nc"


def test_an_unterminated_sandbox_logins_block_is_hidden_to_the_end() -> None:
    updated = _read_updated_output(
        _hide_sandbox_logins(_bash_payload("top\n", f"{_LOGINS_OPEN}\nuser / pw-invented\nmore"), "")
    )
    assert updated["stdout"] == "top\n"
    assert updated["stderr"] == gbridge.SANDBOX_LOGINS_HIDDEN


def test_a_bash_result_without_the_marker_is_left_alone_and_nothing_is_emitted() -> None:
    assert _hide_sandbox_logins(_bash_payload("just output"), "") == ""
    assert _hide_sandbox_logins(_bash_payload("just output"), '{"x": 1}') == '{"x": 1}'


def _codex_bash_payload(output: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": "gh pr view 1 --comments"}, "tool_response": output}


def test_a_sandbox_logins_block_in_a_codex_result_is_hidden_by_a_block_decision() -> None:
    body = f"Sandbox Ready\n{_LOGINS_OPEN}\nadmin@example.test / hunter2-invented\n{_LOGINS_CLOSE}\nbye\n"
    reply = json.loads(_hide_sandbox_logins(_codex_bash_payload(body), ""))
    assert reply["decision"] == "block"
    hidden = f"Sandbox Ready\n{gbridge.SANDBOX_LOGINS_HIDDEN}\nbye\n"
    assert reply["reason"] == gbridge.CODEX_HIDDEN_OUTPUT_HEADER + hidden
    assert reply["hookSpecificOutput"] == {"hookEventName": "PostToolUse"}


def test_a_codex_result_without_the_marker_is_left_alone() -> None:
    assert _hide_sandbox_logins(_codex_bash_payload("just output"), "") == ""
    assert _hide_sandbox_logins(_codex_bash_payload("just output"), '{"x": 1}') == '{"x": 1}'


def test_the_codex_block_decision_keeps_the_additional_context() -> None:
    own = hooks.convert_context_to_hook_output("PostToolUse", "mail for you")
    reply = json.loads(_hide_sandbox_logins(_codex_bash_payload(f"{_LOGINS_OPEN}\npw-invented"), own))
    assert reply["hookSpecificOutput"]["additionalContext"] == "mail for you"
    assert reply["decision"] == "block"
    assert "pw-invented" not in reply["reason"]
    assert "updatedToolOutput" not in reply["hookSpecificOutput"]


_CODEX_CUT = (
    "Warning: truncated output (original token count: 50284)\nTotal output lines: 2365\n\n"
    "head\n…40284 tokens truncated…\ntail"
)


def test_a_cut_codex_result_of_a_github_command_is_withheld_with_the_part_the_hook_saw() -> None:
    reply = json.loads(_hide_sandbox_logins(_codex_bash_payload(_CODEX_CUT), ""))
    assert reply["decision"] == "block"
    assert reply["reason"] == gbridge.CODEX_UNCHECKED_OUTPUT_HEADER + _CODEX_CUT


def test_a_cut_codex_result_of_another_command_is_left_alone() -> None:
    payload = {**_codex_bash_payload(_CODEX_CUT), "tool_input": {"command": "pytest -q"}}
    assert _hide_sandbox_logins(payload, "") == ""


def test_a_cut_codex_result_with_the_block_in_its_visible_part_is_withheld_whole() -> None:
    cut = f"{_CODEX_CUT}\n{_LOGINS_OPEN}\npw-invented\n{_LOGINS_CLOSE}"
    reply = json.loads(_hide_sandbox_logins(_codex_bash_payload(cut), ""))
    assert reply["reason"] == gbridge.CODEX_WITHHELD_OUTPUT


def _go_escaped(marker: str) -> str:
    return marker.replace("<", "\\u003c").replace(">", "\\u003e")


@pytest.mark.parametrize("marker", [_LOGINS_OPEN, _LOGINS_CLOSE, _go_escaped(_LOGINS_OPEN), _go_escaped(_LOGINS_CLOSE)])
def test_a_cut_codex_result_showing_one_marker_is_withheld_whole(marker: str) -> None:
    cut = f"{_CODEX_CUT}\nuser / pw-invented\n{marker}\nend"
    payload = {**_codex_bash_payload(cut), "tool_input": {"command": "cat saved.txt"}}
    reply = json.loads(_hide_sandbox_logins(payload, ""))
    assert reply["decision"] == "block"
    assert reply["reason"] == gbridge.CODEX_WITHHELD_OUTPUT


def test_a_codex_result_with_only_a_closing_marker_is_hidden_from_the_start() -> None:
    body = f"user / pw-invented\n{_LOGINS_CLOSE}\nbye"
    reply = json.loads(_hide_sandbox_logins(_codex_bash_payload(body), ""))
    assert reply["reason"] == f"{gbridge.CODEX_HIDDEN_OUTPUT_HEADER}{gbridge.SANDBOX_LOGINS_HIDDEN}\nbye"


def test_a_claude_result_with_only_a_closing_marker_is_hidden_from_the_start() -> None:
    updated = _read_updated_output(_hide_sandbox_logins(_bash_payload(f"pw-invented\n{_LOGINS_CLOSE}\nok"), ""))
    assert updated["stdout"] == f"{gbridge.SANDBOX_LOGINS_HIDDEN}\nok"


def test_closing_markers_that_lost_their_opening_one_hide_from_the_start_after_a_whole_block() -> None:
    body = f"{_LOGINS_OPEN}\npw-first\n{_LOGINS_CLOSE}\npw-second\n{_LOGINS_CLOSE}\npw-third\n{_LOGINS_CLOSE}\nbye"
    reply = json.loads(_hide_sandbox_logins(_codex_bash_payload(body), ""))
    assert reply["reason"] == f"{gbridge.CODEX_HIDDEN_OUTPUT_HEADER}{gbridge.SANDBOX_LOGINS_HIDDEN}\nbye"


def test_a_codex_result_that_only_mentions_sandbox_logins_passes_with_the_own_reply() -> None:
    own = hooks.convert_context_to_hook_output("PostToolUse", "mail")
    mention = "the hook hides sandbox-logins blocks"
    assert _hide_sandbox_logins(_codex_bash_payload(mention), own) == own
    already_hidden = f"a\n{gbridge.SANDBOX_LOGINS_HIDDEN}\nb"
    assert _hide_sandbox_logins(_codex_bash_payload(already_hidden), "") == ""


def test_a_claude_reply_has_no_block_decision() -> None:
    reply = json.loads(_hide_sandbox_logins(_bash_payload(f"{_LOGINS_OPEN}\npw-invented"), ""))
    assert "decision" not in reply
    assert "reason" not in reply


def test_the_marker_in_another_tool_is_left_alone() -> None:
    payload = {**_bash_payload(f"{_LOGINS_OPEN}\npw-invented"), "tool_name": "Read"}
    assert _hide_sandbox_logins(payload, "") == ""


@pytest.mark.parametrize("encoder", ["gh_api", "go_json"])
def test_the_json_escaped_form_of_a_sandbox_logins_block_is_hidden(encoder: str) -> None:
    body = f"Ready\n{_LOGINS_OPEN}\nuser / pw-invented\n{_LOGINS_CLOSE}\nend"
    escaped = json.dumps({"body": body})
    if encoder == "go_json":
        escaped = escaped.replace("<", "\\u003c").replace(">", "\\u003e")
    updated = _read_updated_output(_hide_sandbox_logins(_bash_payload(escaped), ""))
    assert "pw-invented" not in str(updated["stdout"])
    shown = str(updated["stdout"]).replace(gbridge.SANDBOX_LOGINS_HIDDEN, "X")
    assert json.loads(shown)["body"] == "Ready\nX\nend"


def test_the_hidden_result_joins_the_additional_context_in_one_reply() -> None:
    own = hooks.convert_context_to_hook_output("PostToolUse", "mail for you")
    reply = json.loads(_hide_sandbox_logins(_bash_payload(f"{_LOGINS_OPEN}\npw-invented"), own))
    specific = reply["hookSpecificOutput"]
    assert specific["additionalContext"] == "mail for you"
    assert specific["hookEventName"] == "PostToolUse"
    assert specific["updatedToolOutput"]["stdout"] == gbridge.SANDBOX_LOGINS_HIDDEN


def test_run_hook_hides_sandbox_logins_in_a_post_tool_use_reply(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _bash_payload(f"{_LOGINS_OPEN}\nuser / pw-invented\n{_LOGINS_CLOSE}")
    own = hooks.HookResult(None, hooks.convert_context_to_hook_output("PostToolUse", "mail"), "ok")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(hooks, "load_config", Config)
    monkeypatch.setattr(hooks, "connect", Mock(return_value=sqlite3.connect(":memory:")))
    monkeypatch.setattr(hooks, "handle_hook", Mock(return_value=own))
    monkeypatch.setattr(hooks, "record_typing_that_ran", Mock())
    hooks.run_hook("PostToolUse")
    specific = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert specific["additionalContext"] == "mail"
    assert specific["updatedToolOutput"]["stdout"] == gbridge.SANDBOX_LOGINS_HIDDEN
