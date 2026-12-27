import json
import subprocess
import sys

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess, free_port, http_request, wait_up
from test_reviews import REF, add_session, make_pr

from bridge.db import transaction
from bridge.procinfo import process_start_ms
from bridge.reviews import store_open_prs


def test_state_has_links_attention_and_counts(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str
) -> None:
    pid = spawn_process(env={"AGTERM_PANE_ID": "PANE-1", "AGTERM_SESSION_ID": "TAB-1"})
    bridge_env.write_session_file(pid, "conv-s")
    repo = bridge_env.root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "feat/abc-9"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:acme/web.git"], cwd=repo, check=True)
    payload = {"session_id": "conv-s", "cwd": str(repo), "prompt": "<b>fix</b> ABC-7 and PR #12", "prompt_id": "p"}
    bridge_env.hook("UserPromptSubmit", payload, pid)
    bridge_env.hook("Notification", {"session_id": "conv-s", "cwd": str(repo), "message": "allow?"}, pid)

    state = json.loads(http_request(dashboard + "/api/state"))

    [session] = state["sessions"]
    assert session["last_prompt"] == "<b>fix</b> ABC-7 and PR #12"
    assert session["attention"] == "permission"
    assert {link["url"] for link in session["links"]} == {
        "https://github.com/acme/web/tree/feat/abc-9",
        "https://github.com/acme/web/pull/12",
        "https://tracker.example/issue/ABC-7",
        "https://tracker.example/issue/ABC-9",
    }
    bridge_env.hook("Stop", {"session_id": "conv-s", "cwd": str(repo), "last_assistant_message": "done"}, pid)
    cleared = json.loads(http_request(dashboard + "/api/state"))["sessions"][0]
    assert (cleared["attention"], cleared["status"]) == (None, "idle")


def test_locked_tabs_and_workspaces_are_left_out(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str
) -> None:
    tabs = {"PANE-1": ("Work", "Visible"), "PANE-2": ("🔒 Private", "Inside"), "PANE-3": ("Work", "🔐 Mine")}
    workspaces: dict[str, list[dict[str, object]]] = {}
    for pane, (workspace, tab) in tabs.items():
        workspaces.setdefault(workspace, []).append({"name": tab, "surfaces": [{"paneID": pane}]})
    tree = [{"name": name, "sessions": sessions} for name, sessions in workspaces.items()]
    bridge_env.stub_tree.write_text(json.dumps({"ok": True, "result": {"tree": {"workspaces": tree}}}))
    pids: dict[str, int] = {}
    for n, pane in enumerate(tabs, start=1):
        pid = pids[pane] = spawn_process(env={"AGTERM_PANE_ID": pane})
        bridge_env.write_session_file(pid, f"conv-{n}")
        bridge_env.hook("UserPromptSubmit", {"session_id": f"conv-{n}", "prompt": "x", "prompt_id": "p"}, pid)
    assert bridge_env.cli("tell-user", "from a locked tab", pid=pids["PANE-2"]).returncode == 0
    bridge_env.cli("sessions")

    state = json.loads(http_request(dashboard + "/api/state"))

    assert [s["tab_name"] for s in state["sessions"]] == ["Visible"]
    assert state["items"] == []


def test_items_need_explicit_resolve_and_can_be_undone(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str
) -> None:
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-i")
    bridge_env.hook("UserPromptSubmit", {"session_id": "conv-i", "prompt": "x"}, pid)
    bridge_env.cli("tell-user", "PR ready to merge", "--action", pid=pid)

    resolved = http_request(dashboard + "/api/items/1/resolve", post=True)
    again = http_request(dashboard + "/api/items/1/resolve", post=True, expect=409)
    after_resolve = json.loads(http_request(dashboard + "/api/state"))["items"]
    http_request(dashboard + "/api/items/1/unresolve", post=True)
    after_undo = json.loads(http_request(dashboard + "/api/state"))["items"]

    assert json.loads(resolved) == {"ok": True}
    assert json.loads(again) == {"ok": False}
    assert after_resolve[0]["resolved_at"] is not None, "handled items stay visible for undo"
    assert after_undo[0]["resolved_at"] is None


def test_jump_selects_the_agterm_tab(bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str) -> None:
    agterm = {"AGTERM_PANE_ID": "PANE-7", "AGTERM_SESSION_ID": "TAB-7"}
    pid = spawn_process(env=agterm)
    bridge_env.write_session_file(pid, "conv-j")
    bridge_env.hook("UserPromptSubmit", {"session_id": "conv-j", "prompt": "x"}, pid, agterm)

    jumped = json.loads(http_request(dashboard + "/api/sessions/PANE-7/jump", post=True))
    unknown = http_request(dashboard + "/api/sessions/NOPE/jump", post=True, expect=409)

    assert jumped["ok"] is True
    assert "session select --target TAB-7" in bridge_env.stub_log.read_text()
    assert (bridge_env.root / "open.log").read_text() == "-a agterm\n"
    assert json.loads(unknown)["ok"] is False


def test_foreign_host_origin_and_missing_header_are_refused(dashboard: str) -> None:
    port = dashboard.rsplit(":", 1)[1]
    http_request(dashboard + "/api/state", headers={"Host": f"evil.example:{port}"}, expect=403)
    http_request(dashboard + "/api/items/1/resolve", post=True, headers={"Origin": "http://evil.example"}, expect=403)
    http_request(dashboard + "/api/items/1/resolve", post=True, headers={"X-Bridge": ""}, expect=403)


def test_merge_ok_needs_a_trusted_request_and_the_shown_head(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str
) -> None:
    pid = spawn_process()
    conn = bridge_env.connect()
    with transaction(conn):
        store_open_prs(conn, [make_pr(bot_cleared=True, bot_approved=True)], 500)
        add_session(conn, "c1", "worker", branch="dev/x")
        # The running service ends a session whose process is not alive, so the owner needs a live one.
        conn.execute("UPDATE instances SET pid = ?, proc_start_ms = ?", (pid, process_start_ms(pid)))
    url = dashboard + "/api/reviews/Org/app/7/merge-ok"
    port = dashboard.rsplit(":", 1)[1]

    http_request(url, post=True, data={"head_oid": "a1"}, headers={"Origin": "http://evil.example"}, expect=403)
    http_request(url, post=True, data={"head_oid": "a1"}, headers={"X-Bridge": ""}, expect=403)
    http_request(url, post=True, data={"head_oid": "a1"}, headers={"Host": f"evil.example:{port}"}, expect=403)
    http_request(url, post=True, data={"head_oid": "<b>"}, expect=400)
    stale = json.loads(http_request(url, post=True, data={"head_oid": "a0"}, expect=409))
    assert conn.execute("SELECT count(*) FROM review_merge_oks").fetchone()[0] == 0

    sent = json.loads(http_request(url, post=True, data={"head_oid": "a1"}))

    assert "new commits" in stale["detail"]
    assert sent == {"ok": True, "detail": "worker"}
    rows = conn.execute("SELECT ref, head_oid, sent_to FROM review_merge_oks").fetchall()
    assert [tuple(row) for row in rows] == [(REF, "a1", "worker")]


def post_theme(url: str, body: bytes, headers: dict[str, str]) -> int:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url + "/theme", data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def test_the_theme_choice_is_kept_from_a_sandboxed_doc_and_nowhere_else(bridge_env: BridgeEnv, dashboard: str) -> None:
    from pathlib import Path

    kept = Path(bridge_env.env["BRIDGE_STATE_DIR"]) / "theme"
    port = dashboard.rsplit(":", 1)[1]

    assert post_theme(dashboard, b"dark", {"Origin": "http://evil.example"}) == 403
    assert post_theme(dashboard, b"dark", {"Host": f"evil.example:{port}"}) == 403
    assert post_theme(dashboard, b"<b>", {"Origin": "null"}) == 400
    assert not kept.exists()

    assert post_theme(dashboard, b"dark", {"Origin": "null"}) == 204
    assert kept.read_text() == "dark\n"
    assert post_theme(dashboard, b"auto", {"Origin": dashboard}) == 204
    assert kept.read_text() == "auto\n"


def test_the_stats_page_carries_its_numbers_and_the_guild_page_links_it(dashboard: str) -> None:
    page = http_request(f"{dashboard}/stats")
    data = json.loads(page.split("const DATA = ", 1)[1].split(";\n", 1)[0])
    assert {line["group"] for line in data["lines"]} >= {"Messages", "Questions", "PRs"}
    assert data["github"]["error"] == "review_author is not set", "no account configured: GitHub is not read"
    assert data["skipped_records"] == 0
    assert 'href="/stats"' in http_request(f"{dashboard}/")
    for query in ("?period=week", "?period=nonsense"):
        page_html = http_request(f"{dashboard}/stats{query}")
        assert "period" not in json.loads(page_html.split("const DATA = ", 1)[1].split(";\n", 1)[0]), (
            "only the recorded page groups"
        )


@pytest.mark.parametrize("second", [False, True])
def test_only_a_second_guilds_page_is_told_its_name(bridge_env: BridgeEnv, second: bool) -> None:
    env = {**bridge_env.env, **({"GUILD_HOME": str(bridge_env.root / ".guild-demo")} if second else {})}
    port = free_port()
    server = subprocess.Popen([str(VENV_BIN / "bridge"), "serve", "--port", str(port)], env=env)
    try:
        wait_up(f"http://127.0.0.1:{port}")
        guild = json.loads(http_request(f"http://127.0.0.1:{port}/api/guild"))
    finally:
        server.terminate()
        server.wait()

    assert {key: guild[key] for key in guild if key == "guild_name"} == ({"guild_name": "demo"} if second else {})


def test_the_service_raises_a_low_open_file_limit_and_leaves_a_higher_one() -> None:
    code = """
import resource
from bridge.serve import OPEN_FILE_LIMIT, raise_open_file_limit
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
for soft in (256, OPEN_FILE_LIMIT + 1):
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    raise_open_file_limit()
    print(resource.getrlimit(resource.RLIMIT_NOFILE)[0] - OPEN_FILE_LIMIT)
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    assert done.stdout.split() == ["0", "1"]
