import json
import subprocess
from pathlib import Path

from conftest import BridgeEnv, SpawnProcess
from test_guild_chat import DIALOG_SCREEN
from test_leads import Team

from bridge.config import Config
from bridge.leads import LOCKED_TAB_REFUSAL, NOT_MEMBER_REFUSAL
from bridge.watcher import BlockedTab, notify_blocked_tabs


def turn_members_only_on(bridge_env: BridgeEnv) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "members_only = true\n")


def refused(done: subprocess.CompletedProcess[str], reason: str) -> bool:
    return done.returncode == 2 and reason in done.stderr


def test_a_tab_outside_guild_is_registered_but_told_nothing(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    turn_members_only_on(bridge_env)
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0

    lead_turn = team.prompt(team.a, "conv-a", "next step")
    outside_turn = team.prompt(team.b, "conv-b", "next step")
    with bridge_env.connect() as db:
        registered = db.execute("SELECT 1 FROM instances WHERE conversation_id = 'conv-b'").fetchone()

    assert "[guild] You are Alex" in lead_turn
    assert registered is not None and outside_turn == ""


def test_bridge_commands_refuse_a_tab_outside_guild_and_a_send_to_it(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    turn_members_only_on(bridge_env)
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0

    for args in (
        ("post", "insight", "a result"),
        ("tell-user", "a result"),
        ("focus", "my task"),
        ("board", "heads-up"),
        ("send", "alex", "hello"),
        ("claim", "pr:7"),
    ):
        assert refused(bridge_env.cli(*args, pid=team.b), NOT_MEMBER_REFUSAL), args
    assert bridge_env.cli("focus", "the lead's task", pid=team.a).returncode == 0
    to_outside = bridge_env.cli("send", "old-b", "hello", pid=team.a)
    assert to_outside.returncode != 0 and "old-b is outside Guild" in to_outside.stderr


def test_a_tab_under_a_lead_is_in_guild(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    turn_members_only_on(bridge_env)
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    tree = json.loads(bridge_env.stub_tree.read_text())
    for workspace in tree["result"]["tree"]["workspaces"]:
        for tab in workspace["sessions"]:
            if tab["id"] == "TAB-B":
                tab["parent"] = "TAB-A"
    bridge_env.stub_tree.write_text(json.dumps(tree))
    bridge_env.cli("sessions")

    assert bridge_env.cli("focus", "the worker's task", pid=team.b).returncode == 0
    assert "old-b is outside Guild" not in bridge_env.cli("send", "old-b", "hello", pid=team.a).stderr


def test_a_lead_in_a_locked_workspace_is_outside_guild(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    team.write_tree(workspace_a="\U0001f512 MISC")
    bridge_env.cli("sessions")

    turn = team.prompt(team.a, "conv-a", "next step")
    post = bridge_env.cli("post", "insight", "a result", pid=team.a)
    unlocked = bridge_env.cli("post", "insight", "a result", pid=team.b)

    assert turn == ""
    assert refused(post, LOCKED_TAB_REFUSAL)
    assert unlocked.returncode == 0, "without members_only every unlocked tab takes part, as before"


def test_a_new_tab_in_a_locked_workspace_cannot_post_before_any_reconcile(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    Team(bridge_env, spawn_process)
    agterm = {"AGTERM_PANE_ID": "PANE-N", "AGTERM_SESSION_ID": "TAB-N"}
    fresh = spawn_process(env=agterm)
    bridge_env.write_session_file(fresh, "conv-n")
    tree = json.loads(bridge_env.stub_tree.read_text())
    new_tab = {"id": "TAB-N", "name": "New", "surfaces": [{"paneID": "PANE-N"}]}
    tree["result"]["tree"]["workspaces"].append({"id": "WS-L", "name": "\U0001f512 MISC", "sessions": [new_tab]})
    bridge_env.stub_tree.write_text(json.dumps(tree))
    bridge_env.hook(
        "SessionStart", {"session_id": "conv-n", "cwd": str(bridge_env.root), "source": "startup"}, fresh, agterm
    )

    assert refused(bridge_env.cli("post", "insight", "a result", pid=fresh), LOCKED_TAB_REFUSAL)


def test_a_blocked_tab_outside_guild_is_not_reported(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    config = Config(members_only=True)
    with bridge_env.connect() as conn:
        conn.execute(
            "INSERT INTO tab_parents (agterm_session, parent_session) VALUES ('W-1', 'TAB-A'), ('W-2', 'TAB-B')"
        )
        blocked = [BlockedTab("W-1", "Task", "TAB-A"), BlockedTab("W-2", "Other", "TAB-B")]
        screens = {"W-1": DIALOG_SCREEN, "W-2": DIALOG_SCREEN}
        notify_blocked_tabs(conn, config, blocked, screens, 1_000_000)
        sent = notify_blocked_tabs(conn, config, blocked, screens, 1_121_000)

    assert [recipient.handle for _, recipient in sent] == ["alex"], "W-2 sits under a tab outside Guild"
