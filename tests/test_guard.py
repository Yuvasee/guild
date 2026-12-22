import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Generator
from pathlib import Path
from unittest import mock

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess
from test_board import Pair

from bridge.config import Config
from bridge.db import transaction
from bridge.empty_files import EMPTY_BLOB, map_raw_diff_to_new_empty_files
from bridge.guard import (
    GITHUB_STALE_S,
    Unreadable,
    find_merge_blocks,
    map_command_to_targets,
    map_merge_blocks_to_lines,
    sync_claims_flag,
)
from bridge.install import convert_event_to_command


def repo(path: Path, branch: str = "feat/x") -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=path, check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:Acme/Web.git"], cwd=path, check=True)
    subprocess.run(["git", "remote", "add", "fork", "git@github.com:me/web.git"], cwd=path, check=True)
    return path


def keys(command: str, cwd: Path) -> list[str]:
    return [t.key for t in map_command_to_targets(command, str(cwd))]


def test_push_and_merge_commands_map_to_claim_keys(tmp_path: Path) -> None:
    web = repo(tmp_path / "web")
    other = repo(tmp_path / "other", branch="main")
    assert keys("git push", web) == ["branch:acme/web:feat/x"]
    assert keys("git push -u origin HEAD", web) == ["branch:acme/web:feat/x"]
    assert keys("git push --force-with-lease origin feat/x:refs/heads/release", web) == ["branch:acme/web:release"]
    assert keys("git push fork feat/x", web) == ["branch:me/web:feat/x"]
    assert keys(f"cd {other} && git push", web) == ["branch:acme/web:main"]
    assert keys(f"git -C {other} push origin +topic", web) == ["branch:acme/web:topic"]
    assert keys("git push --all", web) == ["branch:acme/web:"]
    assert keys("git push origin feat/x --tags", web) == ["branch:acme/web:feat/x"]
    assert keys("git push --prune origin feat/x", web) == ["branch:acme/web:feat/x"]
    assert keys("git push origin --tags", web) == []
    assert keys("git push --prune", web) == ["branch:acme/web:feat/x"]
    assert keys("git push --all --prune origin", web) == ["branch:acme/web:"]
    assert keys("GIT_TRACE=1 git push origin a b", web) == ["branch:acme/web:a", "branch:acme/web:b"]
    assert keys("gh pr merge 12 --squash", web) == ["pr:acme/web#12"]
    assert keys("gh pr merge https://github.com/Acme/Api/pull/7", web) == ["pr:acme/api#7"]
    assert keys("gh pr close -R acme/api feat/y", web) == ["branch:acme/api:feat/y"]
    assert keys("gh pr merge", web) == ["branch:acme/web:feat/x"]
    assert keys("gh pr ready 12", web) == ["pr:acme/web#12"]
    assert keys("gh pr ready --undo", web) == ["branch:acme/web:feat/x"]
    assert keys("gh pr edit --title 'New name' -B main --add-label bug 12", web) == ["pr:acme/web#12"]
    assert keys("gh pr edit -tTitle -R acme/api feat/y", web) == ["branch:acme/api:feat/y"]


def test_read_only_commands_are_not_targets(tmp_path: Path) -> None:
    web = repo(tmp_path / "web")
    for command in ("git status", "git log --oneline", "gh pr view 12", "gh pr list", "echo git push", "helm list"):
        assert keys(command, web) == [], command
    assert keys("git fetch && git rebase origin/main", web) == []


def test_guard_denies_push_over_another_sessions_claim(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pair = Pair(bridge_env, spawn_process)
    web = repo(bridge_env.root / "web")
    claimed = bridge_env.cli("claim", "branch:acme/web:feat/x", "--offline", "--reason", "rebasing", pid=pair.a)
    assert claimed.returncode == 0, claimed.stderr

    from_b = _run_guard(bridge_env, pair.b, "conv-b", "git push origin feat/x", web)
    from_a = _run_guard(bridge_env, pair.a, "conv-a", "git push origin feat/x", web)
    unrelated = _run_guard(bridge_env, pair.b, "conv-b", "git push origin feat/other", web)

    decision = json.loads(from_b)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "branch:acme/web:feat/x is reserved by session a (rebasing)" in decision["permissionDecisionReason"]
    assert 'bridge send a "need branch:acme/web:feat/x' in decision["permissionDecisionReason"]
    assert from_a == "" and unrelated == ""


@pytest.mark.parametrize("command", ["gh pr ready 12", "gh pr ready 12 --undo", "gh pr edit 12 --add-label bug"])
def test_marking_ready_or_editing_a_pr_another_session_holds_is_refused(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, command: str
) -> None:
    pair = Pair(bridge_env, spawn_process)
    web = repo(bridge_env.root / "web")
    claimed = bridge_env.cli("claim", "pr:acme/web#12", "--offline", "--reason", "fixing CI", pid=pair.a)
    assert claimed.returncode == 0, claimed.stderr

    refused = _denial(_run_guard(bridge_env, pair.b, "conv-b", command, web))
    assert refused is not None and "pr:acme/web#12 is reserved by session a (fixing CI)" in refused
    assert _denial(_run_guard(bridge_env, pair.a, "conv-a", command, web)) is None
    assert _denial(_run_guard(bridge_env, pair.b, "conv-b", command.replace("12", "13"), web)) is None


def test_guard_is_inert_without_claims(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pair = Pair(bridge_env, spawn_process)
    web = repo(bridge_env.root / "web")
    assert _run_guard(bridge_env, pair.b, "conv-b", "git push", web) == ""
    assert not (bridge_env.state_dir / "claims-active").exists()


def _run_guard(bridge_env: BridgeEnv, pid: int, conversation: str, command: str, cwd: Path) -> str:
    guard = convert_event_to_command(str(VENV_BIN / "bridge-hook"), "PreToolUse")
    payload = json.dumps(
        {"session_id": conversation, "cwd": str(cwd), "tool_name": "Bash", "tool_input": {"command": command}}
    )
    env = {**bridge_env.env, "CLAUDE_PID": str(pid)}
    done = subprocess.run(["/bin/sh", "-c", guard], input=payload, env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _commit(path: Path, files: dict[str, str], message: str) -> None:
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    subprocess.run(["git", "add", "--", *files], cwd=path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", message],
        cwd=path, check=True,
    )  # fmt: skip


def _denial(output: str) -> str | None:
    decision: dict[str, str] = json.loads(output)["hookSpecificOutput"] if output.strip() else {}
    return decision.get("permissionDecisionReason") if decision.get("permissionDecision") == "deny" else None


@pytest.fixture
def outside_pytest() -> Generator[Path]:
    """A checkout whose path holds no word of the shell gate, as pytest's own temp paths do."""
    path = Path(tempfile.mkdtemp(prefix="gs-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_a_push_starts_the_hook_without_any_claim(tmp_path: Path) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps(
        {"session_id": "c", "cwd": "/repo/web", "tool_name": "Bash", "tool_input": {"command": "git push"}}
    )

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")], input=payload, capture_output=True, text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}, check=False,
    )  # fmt: skip

    assert done.stdout.strip() == "started"


def test_a_push_that_adds_an_empty_file_is_refused_naming_it(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    pair = Pair(bridge_env, spawn_process)
    web = repo(outside_pytest / "web")
    _commit(web, {"README.md": "web\n", "old-empty": ""}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feat/x", "HEAD"], cwd=web, check=True)
    _commit(web, {"app/main.py": "print(1)\n", "app/0": "", "app/later": "draft\n"}, "stray")
    _commit(web, {"app/later": "", "caf\u00e9.txt": ""}, "emptied")

    refused = [
        _denial(_run_guard(bridge_env, pair.a, "conv-a", command, cwd))
        for command, cwd in (("git push", web), ("git push origin HEAD:feat/y", web), ("git push", web / "app"))
    ]

    assert not (bridge_env.state_dir / "claims-active").exists()
    expected = "adds empty files: app/0, app/later, caf\u00e9.txt."
    assert all(reason is not None and expected in reason for reason in refused), refused


def test_a_push_of_allowed_empty_files_a_filled_one_a_renamed_one_or_one_already_pushed_goes(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    pair = Pair(bridge_env, spawn_process)
    web = repo(outside_pytest / "web")
    _commit(web, {"old-empty": "", "keep-empty": ""}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feat/x", "HEAD"], cwd=web, check=True)
    _commit(web, {"pkg/__init__.py": "", "data/.gitkeep": "", "notes.md": ""}, "scaffold")
    _commit(web, {"notes.md": "filled\n"}, "fill")
    scaffolded = _denial(_run_guard(bridge_env, pair.a, "conv-a", "git push", web))
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feat/x", "HEAD"], cwd=web, check=True)
    (web / "docs").mkdir()
    subprocess.run(["git", "mv", "old-empty", "docs/new-empty"], cwd=web, check=True)
    _commit(web, {}, "move")

    assert scaffolded is None
    assert _denial(_run_guard(bridge_env, pair.a, "conv-a", "git push", web)) is None


def test_an_empty_file_moved_to_an_allowed_name_excuses_no_stray_beside_it() -> None:
    def raw(status: str, path: str) -> str:
        blobs = f"{EMPTY_BLOB} {'0' * 40}" if status == "D" else f"{'0' * 40} {EMPTY_BLOB}"
        return f":100644 100644 {blobs} {status}\0{path}\0"

    moved_and_stray = raw("D", "old-empty") + raw("A", "pkg/__init__.py") + raw("A", "stray")
    moved_only = raw("D", "old-empty") + raw("A", "docs/new-empty")

    assert map_raw_diff_to_new_empty_files(moved_and_stray) == ["stray"]
    assert map_raw_diff_to_new_empty_files(moved_only) == []


def test_parsing_cases_from_review(tmp_path: Path) -> None:
    web = repo(tmp_path / "web")
    other = repo(tmp_path / "other", branch="main")
    assert keys("printf 'hello;git push origin main;world'", web) == []
    assert keys(f"false || cd {other}; git push", web) == []
    assert keys("git push --dry-run", web) == []
    assert keys("git push origin --delete feat/x", web) == ["branch:acme/web:feat/x"]
    assert keys("git push -d origin feat/x refs/heads/feat/y", web) == [
        "branch:acme/web:feat/x",
        "branch:acme/web:feat/y",
    ]
    assert keys("git checkout release && git push", web) == ["branch:acme/web:release"]
    assert keys("git push origin 'refs/heads/*:refs/heads/*'", web) == []
    assert keys("cat <<EOF\ngit push\nEOF", web) == []
    assert keys("echo done # git push", web) == []
    assert keys("printf '%s\\n' 'helm upgrade app -n staging'", web) == []
    assert keys("printf '%s\\n' ';' git push origin main", web) == []
    assert keys("git push -nq origin main", web) == []
    assert keys("git push git@github.com:me/fork.git HEAD", web) == []
    assert keys(f"false && cd {other}; git push origin main", web) == []
    assert keys(f"make && cd {other} && git push origin main", web) == ["branch:acme/web:main"]
    assert keys("git -c push.default=upstream push", web) == []
    assert keys("git -cpush.default=upstream push", web) == []
    assert keys("printf %s foo\\; git push origin main", web) == []
    assert keys("git push origin 'ma'in", web) == ["branch:acme/web:main"]
    assert keys("cat <<'X' > notes.md\ngit push origin main\nX\ngit status", web) == []
    assert keys("echo '<<EOF'\ngit push origin main", web) == ["branch:acme/web:main"]
    assert keys("cat <<EOF\n EOF \ngit push origin main\nEOF\ngit status", web) == []
    (web / ".git" / "config").write_text((web / ".git" / "config").read_text() + '[remote "origin"]\n\tpushurl = x\n')
    unreadable: list[Unreadable] = []
    # The Mac keeps its best reading, so a claim still holds, and fails closed where it must (hosts).
    assert [t.key for t in map_command_to_targets("git push", str(web), unreadable)] == ["branch:acme/web:feat/x"]
    assert [u.text for u in unreadable] == ["git push"]


def test_shell_gate_reaches_python_for_spaced_and_dash_c_forms(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    pair = Pair(bridge_env, spawn_process)
    web = repo(bridge_env.root / "web")
    bridge_env.cli("claim", "branch:acme/web:feat/x", "--offline", pid=pair.a)
    assert "deny" in _run_guard(bridge_env, pair.b, "conv-b", "git  push", web)
    assert "deny" in _run_guard(bridge_env, pair.b, "conv-b", f"git -C {web} push", bridge_env.root)


def test_forced_takeover_raises_a_blocker_item(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pair = Pair(bridge_env, spawn_process)
    bridge_env.cli("claim", "env:staging", pid=pair.a)
    forced = bridge_env.cli("claim", "env:staging", "--force", pid=pair.b)
    with bridge_env.connect() as conn:
        items = [tuple(r) for r in conn.execute("SELECT severity, text FROM user_items")]
    assert forced.returncode == 0
    assert items == [("blocker", "b forced a takeover of env:staging from a")]


def test_a_merge_through_the_api_maps_to_its_pr_and_a_read_does_not(tmp_path: Path) -> None:
    web = repo(tmp_path / "web")
    assert keys("gh api -X PUT repos/Acme/Web/pulls/12/merge -f merge_method=squash", web) == ["pr:acme/web#12"]
    assert keys("gh api --method PUT /repos/Acme/Web/pulls/12/merge", web) == ["pr:acme/web#12"]
    assert keys("gh api repos/Acme/Web/pulls/12/merge", web) == []
    assert keys("gh api -X PUT repos/Acme/Web/pulls/12/merge-async -f sha=a1", web) == ["pr:acme/web#12"]
    assert keys("gh api repos/Acme/Web/pulls/12/merge-async/u-1", web) == []


def test_a_merge_waits_for_approval_owners_comments_and_green_ci_by_number_and_by_branch(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    from test_reviews import make_pr

    from bridge.review_merge import store_merge_blocks
    from bridge.reviews import store_open_prs

    pair = Pair(bridge_env, spawn_process)
    web = repo(bridge_env.root / "web")
    now = time.time_ns() // 1_000_000

    def update(sql: str) -> None:
        with bridge_env.connect() as conn, transaction(conn):
            conn.execute(sql)
            store_merge_blocks(conn, Config())
            with mock.patch.dict(os.environ, {"BRIDGE_STATE_DIR": str(bridge_env.state_dir)}):
                sync_claims_flag(conn)

    def refusal(command: str) -> str:
        decision = json.loads(_run_guard(bridge_env, pair.b, "conv-b", command, web))["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny", command
        return str(decision["permissionDecisionReason"])

    with bridge_env.connect() as conn:
        store_open_prs(conn, [make_pr(ref="pr:Acme/Web#12", repo="Acme/Web", number=12, head="feat/x")], 500)
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, ?)", (now,))
    update("UPDATE review_prs SET merge_block = NULL")
    assert "Acme/Web#12 is not mergeable yet: it waits for the owner to publish it or press Merge" in refusal(
        "gh pr merge 12"
    )
    update("""UPDATE review_prs SET approved_by = '["mira"]', bot_cleared = 1, merge_state = 'CLEAN'""")
    assert "a colleague's or the bot's approval does not stand in" in refusal("gh pr merge 12")
    update("UPDATE review_prs SET approved_by = '[]', reviewed_at = 600")
    assert "Acme/Web#12 is not mergeable yet: not approved." in refusal("gh pr merge 12")
    update("""UPDATE review_prs SET approved_by = '["mira"]', open_threads = 1, his_open_threads = 1""")
    for command in ("gh pr merge 12 --squash", "gh pr merge"):
        assert "the owner's comments are open (1 review thread is unresolved)" in refusal(command)
    assert _run_guard(bridge_env, pair.b, "conv-b", "gh pr merge 13", web) == ""
    update("UPDATE review_prs SET open_threads = 0, his_open_threads = 0, checks = 'PENDING'")
    assert "not mergeable yet: CI pending." in refusal("gh pr merge 12")
    update("UPDATE review_prs SET checks = NULL, merge_state = 'BLOCKED'")
    assert "not mergeable yet: blocked on GitHub." in refusal("gh pr merge 12")
    update("""UPDATE review_prs SET merge_state = 'CLEAN', dep_blockers = '["waits for Acme/Lib#3 to merge"]'""")
    assert "waits for Acme/Lib#3 to merge (the PRs its body names merge first" in refusal("gh pr merge 12")
    update("UPDATE review_prs SET dep_blockers = NULL")
    assert (bridge_env.state_dir / "claims-active").exists()
    assert _run_guard(bridge_env, pair.b, "conv-b", "gh pr merge 12", web) == ""
    update("UPDATE review_prs SET approved_by = '[]', checks = 'FAILURE'")
    assert "not mergeable yet: not approved; CI red." in refusal("gh pr merge 12")
    for command in ("gh pr ready 12", "gh pr edit 12 --add-label bug"):
        assert _denial(_run_guard(bridge_env, pair.b, "conv-b", command, web)) is None, command
    update("UPDATE review_prs SET closed_at = 1")
    assert not (bridge_env.state_dir / "claims-active").exists()


def test_a_merge_of_a_pr_that_keeps_its_sandbox_passes(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    from test_reviews import make_pr

    from bridge.reviews import store_open_prs

    pair = Pair(bridge_env, spawn_process)
    web = repo(bridge_env.root / "web")
    now = time.time_ns() // 1_000_000
    with bridge_env.connect() as conn, transaction(conn):
        store_open_prs(
            conn,
            [
                make_pr(
                    ref="pr:Acme/Web#12", number=12, head="feat/x", persist_sandbox=True, repo="Acme/Web",
                    head_oid="c1", approved_by=("mira",),
                )
            ],
            500,
        )  # fmt: skip
        conn.execute("UPDATE review_prs SET reviewed_at = 600, merge_state = 'CLEAN', merge_block = NULL")
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, ?)", (now,))
        with mock.patch.dict(os.environ, {"BRIDGE_STATE_DIR": str(bridge_env.state_dir)}):
            sync_claims_flag(conn)
    out = _run_guard(bridge_env, pair.b, "conv-b", "gh pr merge 12 --squash", web)
    assert "permissionDecision" not in out and "sandbox" not in out


def test_the_merge_guard_drops_the_owners_review_only_where_the_repos_merge_setting_is_alone(tmp_path: Path) -> None:
    from test_reviews import CONFIG, make_pr, with_autonomy

    from bridge.db import connect
    from bridge.reviews import store_open_prs

    web = repo(tmp_path / "web")
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Acme/Web#12", repo="Acme/Web", number=12, head="feat/x")], 500)
        conn.execute("""UPDATE review_prs SET approved_by = '["mira"]', merge_state = 'CLEAN'""")
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
    targets = map_command_to_targets("gh pr merge 12", str(web))
    alone = with_autonomy(CONFIG, {"repo": {"acme/web": {"merge": "alone"}}})
    elsewhere = with_autonomy(CONFIG, {"merge": "alone", "repo": {"Acme/Web": {"merge": "hold"}}})
    for now in (1000, 1000 + GITHUB_STALE_S * 1000 + 1):
        with mock.patch(
            "bridge.review_github.fetch_merge_facts", return_value=(False, True, None, "CLEAN", 0, "a1", (), ())
        ):
            assert find_merge_blocks(conn, alone, targets, now) == []
            [refused] = find_merge_blocks(conn, elsewhere, targets, now)
        assert refused.waits == ("not reviewed by the owner",)


def test_a_stale_queue_reads_github_once_and_an_unreadable_pr_is_refused(tmp_path: Path) -> None:
    from test_reviews import CONFIG, make_pr

    from bridge.db import connect
    from bridge.review_github import GitHubError
    from bridge.reviews import store_open_prs

    web = repo(tmp_path / "web")
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Acme/Web#12", repo="Acme/Web", number=12, head="feat/x")], 500)
        conn.execute("""UPDATE review_prs SET approved_by = '["mira"]', reviewed_at = 600""")
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
    targets = map_command_to_targets("gh pr merge 12", str(web))
    now = 1000 + GITHUB_STALE_S * 1000 + 1
    with mock.patch(
        "bridge.review_github.fetch_merge_facts", return_value=(False, True, "FAILURE", "CLEAN", 0, "a1", (), ())
    ) as fetch:
        [refused] = find_merge_blocks(conn, CONFIG, targets, now)
    assert fetch.call_args.args[:3] == (CONFIG, "Acme/Web", 12)
    assert refused.waits == ("CI red",)
    with mock.patch(
        "bridge.review_github.fetch_merge_facts", return_value=(False, True, None, "CLEAN", 0, "a1", (), ())
    ):
        assert find_merge_blocks(conn, CONFIG, targets, now) == []
    with transaction(conn):
        conn.execute("UPDATE review_prs SET merge_block = '1 review thread is unresolved'")
    with mock.patch(
        "bridge.review_github.fetch_merge_facts", return_value=(False, True, None, "CLEAN", 0, "a1", (), ())
    ):
        assert find_merge_blocks(conn, CONFIG, targets, now) == []
    with mock.patch(
        "bridge.review_github.fetch_merge_facts", return_value=(False, True, None, "CLEAN", 2, "a1", (), ())
    ):
        [threads] = find_merge_blocks(conn, CONFIG, targets, now)
    assert threads.waits == ("comments open",) and threads.merge_block == "2 review threads are unresolved"
    with mock.patch("bridge.review_github.fetch_merge_facts", side_effect=GitHubError("gh failed: timeout")):
        [unread] = find_merge_blocks(conn, CONFIG, targets, now)
    [line] = map_merge_blocks_to_lines([unread], "the owner", "The owner")
    assert "cannot be checked for merging: GitHub could not be read (gh failed: timeout)" in line
    fresh = 1000 + GITHUB_STALE_S * 1000
    # A fresh cache's refusal is confirmed live: it stands when GitHub agrees or can't be read, and lifts when GitHub
    # has moved on (a CI rerun or an approval one poll behind the cache).
    with mock.patch(
        "bridge.review_github.fetch_merge_facts", return_value=(False, True, None, "CLEAN", 1, "a1", (), ())
    ) as fetch:
        [cached] = find_merge_blocks(conn, CONFIG, targets, fresh)
    fetch.assert_called_once()
    assert cached.waits == ("comments open",)
    with mock.patch("bridge.review_github.fetch_merge_facts", side_effect=GitHubError("gh failed: timeout")):
        [kept] = find_merge_blocks(conn, CONFIG, targets, fresh)
    assert kept.waits == ("comments open",) and kept.error is None
    with transaction(conn):
        conn.execute("UPDATE review_prs SET checks = 'PENDING', merge_block = NULL")
    with mock.patch(
        "bridge.review_github.fetch_merge_facts", return_value=(False, True, "SUCCESS", "CLEAN", 0, "a1", (), ())
    ):
        assert find_merge_blocks(conn, CONFIG, targets, fresh) == []
    with transaction(conn):
        conn.execute("UPDATE review_prs SET checks = NULL")
    with mock.patch("bridge.review_github.fetch_merge_facts") as fetch:
        assert find_merge_blocks(conn, CONFIG, targets, fresh) == []
    fetch.assert_not_called()


def test_a_wait_on_a_body_sentence_holds_only_while_the_body_read_live_still_says_it(tmp_path: Path) -> None:
    from test_reviews import CONFIG, make_pr

    from bridge.db import connect
    from bridge.review_deps import map_markdown_to_preconditions
    from bridge.review_github import GitHubError
    from bridge.reviews import store_open_prs

    held_body = "Adds the warp drive. Do not merge until the reactor is cooled."
    [said] = map_markdown_to_preconditions(held_body, "Acme/Web", 13)
    web = repo(tmp_path / "web")
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(
            conn,
            [make_pr(ref=f"pr:Acme/Web#{n}", repo="Acme/Web", number=n, head=f"feat/{n}") for n in (12, 13)],
            500,
        )
        conn.execute("""UPDATE review_prs SET approved_by = '["mira"]', reviewed_at = 600""")
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")

    def blocks(number: int, body: str | Exception) -> list[str]:
        targets = map_command_to_targets(f"gh pr merge {number}", str(web))
        with (
            mock.patch("bridge.review_github.fetch_pr_body", side_effect=[body]) as read,
            mock.patch("bridge.review_github.fetch_merge_facts", side_effect=GitHubError("gh failed: timeout")),
        ):
            refusals = find_merge_blocks(conn, CONFIG, targets, 1000)
        assert read.call_args.args[:2] == ("Acme/Web", 13)
        return [refusal.waits_on or "" for refusal in refusals]

    with transaction(conn):
        conn.execute("UPDATE review_prs SET dep_blockers = ? WHERE number = 13", (json.dumps([said]),))
    assert blocks(13, held_body) == [said]
    assert blocks(13, "Adds the warp drive.") == []
    [stale] = blocks(13, GitHubError("gh failed: timeout"))
    assert stale.startswith(said) and "as of the queue's last poll: reading Acme/Web#13 (gh failed: timeout)" in stale

    with transaction(conn):
        conn.execute(
            "UPDATE review_prs SET siblings = ?, sibling_quotes = ? WHERE number = 12",
            (json.dumps(["pr:Acme/Web#13"]), json.dumps({"pr:Acme/Web#13": ' (its body says: "Goes with #13.")'})),
        )
    assert blocks(12, held_body) == [
        f'goes with Acme/Web#13 (its body says: "Goes with #13."), which is not ready: {said}'
    ]
    assert blocks(12, "Adds the warp drive.") == []


def test_a_wait_on_a_pr_quoting_a_body_sentence_holds_while_the_body_read_live_still_names_that_pr(
    tmp_path: Path,
) -> None:
    from test_reviews import CONFIG, make_pr

    from bridge.db import connect
    from bridge.review_deps import map_dependencies_to_quotes, map_markdown_to_dependencies, map_states_to_blockers
    from bridge.review_github import GitHubError
    from bridge.reviews import store_open_prs

    def map_body_to_waits(body: str, number: int = 13) -> list[str]:
        said = map_markdown_to_dependencies(body, "Acme/Web", number)
        refs = tuple(ref for ref, _ in said)
        return list(map_states_to_blockers(refs, set(), dict.fromkeys(refs, "OPEN"), map_dependencies_to_quotes(said)))

    [stored] = map_body_to_waits("Adds the warp drive. Merge after Acme/Web#12, not before.")
    web = repo(tmp_path / "web")
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(
            conn,
            [make_pr(ref=f"pr:Acme/Web#{n}", repo="Acme/Web", number=n, head=f"feat/{n}") for n in (12, 13, 14)],
            500,
        )
        conn.execute("""UPDATE review_prs SET approved_by = '["mira"]', reviewed_at = 600""")
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
        conn.execute(
            """UPDATE review_prs SET dep_blockers = ?, must_merge = '["Acme/Web#12"]' WHERE number = 13""",
            (json.dumps([stored]),),
        )

    def blocks(*bodies: str | Exception) -> tuple[list[str], list[int]]:
        targets = map_command_to_targets("gh pr merge 13", str(web))
        with (
            mock.patch("bridge.review_github.fetch_pr_body", side_effect=bodies) as read,
            mock.patch("bridge.review_github.fetch_merge_facts", side_effect=GitHubError("gh failed: timeout")),
        ):
            refusals = find_merge_blocks(conn, CONFIG, targets, 1000)
        return [refusal.waits_on or "" for refusal in refusals], [call.args[1] for call in read.call_args_list]

    def quoting(sentence: str) -> str:
        return stored.partition(" (")[0] + f' (its body says: "{sentence}")'

    assert blocks("Adds the warp drive.") == ([], [13]), "the body no longer names the PR"
    edited = "Adds the warp drive. Merge only after Acme/Web#12 is in."
    [now] = map_body_to_waits(edited)
    assert blocks(edited)[0] == [now] and "is in." in now, "the live sentence is quoted"
    for sentence in ("Merge once #12 is merged.", "Do not merge before #12 is merged."):
        assert blocks(f"Adds the warp drive. {sentence}")[0] == [quoting(sentence)], "other words that name it"
    after = "Related: #12 — stacked on this PR (it has this branch), so #12 merges after this PR; it does not wait."
    assert blocks(after) == ([], [13]), "the edited line says the other PR comes after"
    for unclear in (f"{after} Hold it until #12 is in.", "Related: #12 — stacked.", "Is #12 stacked on this PR?",
                    "Is PR #12 stacked on this PR or the reverse?", "#12 is stacked on this PR or the reverse.",
                    "We have not confirmed that #12 is stacked on this PR.", "#12 merges after this PR if it is late.",
                    "Unless it moves, #12 merges after this PR."):  # fmt: skip
        assert len(blocks(unclear)[0]) == 1, "another mention, or no direction, keeps the wait"
    url = "Merge after #12. History: https://github.com/Other/Web/pull/12."
    assert blocks(url)[0] == [quoting("Merge after #12.")], "a link to another repo's #12 does not move the bare #12"
    [[new], _] = blocks("Adds the warp drive. Merge after #14.")
    assert new == (
        "its body now says it merges after Acme/Web#14, which the queue has not read yet: wait for its next poll"
        ' (its body says: "Merge after #14.")'
    )
    [[unread], _] = blocks(GitHubError("gh failed: timeout"))
    assert unread.startswith(stored) and "as of the queue's last poll" in unread

    [sibling_wait] = map_body_to_waits("Merge after Acme/Web#12.", 14)
    with transaction(conn):
        conn.execute(
            """UPDATE review_prs SET dep_blockers = ?, must_merge = '["Acme/Web#12"]' WHERE number = 14""",
            (json.dumps([sibling_wait]),),
        )
        conn.execute(
            """UPDATE review_prs SET siblings = '["pr:Acme/Web#14"]', sibling_quotes = '{}' WHERE number = 13"""
        )
    assert blocks(edited)[1] == [13], "its own live wait decides: the sibling's body is not read"
    with transaction(conn):
        conn.execute("UPDATE review_prs SET dep_blockers = '[]', must_merge = '[]' WHERE number = 13")
    assert blocks("Adds the warp drive.") == ([], [14]), "the sibling's body no longer names the PR"
    [[waits], _] = blocks("Merge once Acme/Web#12 is in.")
    assert "which is not ready" in waits and waits.endswith('(its body says: "Merge once Acme/Web#12 is in.")')


def test_a_merge_refused_for_ci_github_would_not_run_names_github_only_at_the_head_it_was_read_for(
    tmp_path: Path,
) -> None:
    from test_reviews import CONFIG, make_pr

    from bridge.db import connect
    from bridge.review_github import CI_BLOCKED_BY_BILLING, GitHubError
    from bridge.reviews import store_ci_blocked_by, store_open_prs

    web = repo(tmp_path / "web")
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        store_open_prs(conn, [make_pr(ref="pr:Acme/Web#12", repo="Acme/Web", number=12, checks="FAILURE")], 500)
        conn.execute("""UPDATE review_prs SET approved_by = '["mira"]', reviewed_at = 600""")
    targets = map_command_to_targets("gh pr merge 12", str(web))

    def line(live_head: str | None = "a1", live: bool = True) -> str:
        if live:
            facts = mock.patch(
                "bridge.review_github.fetch_merge_facts",
                return_value=(False, True, "FAILURE", "CLEAN", 0, live_head, (), ()),
            )
        else:
            facts = mock.patch("bridge.review_github.fetch_merge_facts", side_effect=GitHubError("gh failed: timeout"))
        with facts:
            [refused] = find_merge_blocks(conn, CONFIG, targets, 1000)
        assert refused.waits == ("CI red",)
        [text] = map_merge_blocks_to_lines([refused], "the owner", "The owner")
        return text

    assert "is not mergeable yet: CI red. The owner's rule" in line()
    with transaction(conn):
        store_ci_blocked_by(conn, "pr:Acme/Web#12", "a1", CI_BLOCKED_BY_BILLING)
    assert (
        "is not mergeable yet: CI didn't run: GitHub billing (not a code failure; rerun the failed jobs once GitHub "
        "runs them again). The owner's rule" in line()
    )
    assert "is not mergeable yet: CI red." in line("b2"), "the reason was read for an older head"
    with transaction(conn):
        conn.execute("INSERT OR REPLACE INTO review_poll (id, ok_at) VALUES (1, 1000)")
    assert "CI didn't run: GitHub billing" in line(live=False), "a fresh queue's own reason stands unconfirmed"


def test_the_live_read_is_short_and_counts_only_owners_unresolved_threads() -> None:
    from test_reviews import CONFIG

    from bridge.review_github import fetch_merge_facts

    def thread(resolved: bool, login: str) -> dict[str, object]:
        return {"isResolved": resolved, "comments": {"nodes": [{"author": {"login": login}}]}}

    review = {"state": "APPROVED", "author": {"__typename": "User", "login": "mira"}}
    answer: dict[str, object] = {"data": {"repository": {"pullRequest": {
        "isDraft": False, "mergeStateStatus": "CLEAN",
        "commits": {"nodes": [{"commit": {"oid": "a1", "statusCheckRollup": None}}]},
        "reviews": {"nodes": [review]},
        "comments": {"nodes": []},
        "reviewThreads": {"nodes": [thread(False, CONFIG.review_author.upper()), thread(True, CONFIG.review_author),
                                    thread(False, "mira")]},
    }}}}  # fmt: skip
    with mock.patch("bridge.review_github.run_gh", return_value=json.dumps(answer)) as gh:
        assert fetch_merge_facts(CONFIG, "Acme/Web", 12) == (False, True, None, "CLEAN", 1, "a1", ("mira",), ())
    assert gh.call_args.args[1] <= 3


def _lint_push(bridge_env: BridgeEnv, pair: Pair, root: Path, files: dict[str, str], on: bool = True) -> str | None:
    if on:
        with Path(bridge_env.env["BRIDGE_CONFIG"]).open("a") as config:
            config.write("actionlint_on_push = true\n")
    web = repo(root / "web")
    _commit(web, {"README.md": "web\n", ".github/workflows/old.yml": "name: old\n"}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feat/x", "HEAD"], cwd=web, check=True)
    _commit(web, files, "change")
    return _denial(_run_guard(bridge_env, pair.a, "conv-a", "git push", web))


def _fake_actionlint(directory: Path, body: str = "") -> Path:
    directory.mkdir()
    (directory / "actionlint").write_text(f"#!/bin/sh\n{body}\n" if body else FAKE_ACTIONLINT)
    (directory / "actionlint").chmod(0o755)
    return directory


# One finding per line with BAD in it, its message the line, marked when it runs in a project with a config.
FAKE_ACTIONLINT = """#!/usr/bin/env python3
import json, os, sys
findings = []
config = os.path.isfile(".github/actionlint.yaml") and os.path.isdir(".git")
for path in sys.argv[3:]:
    for number, line in enumerate(open(path), 1):
        if "BAD" in line:
            message = line.strip() + (" with config" if config else "")
            findings.append({"filepath": path, "line": number, "column": 1, "kind": "fake", "message": message})
print(json.dumps(findings))
sys.exit(1 if findings else 0)
"""
BAD_WORKFLOW = {".github/workflows/ci.yml": "BAD yaml\n"}


def test_a_push_with_a_workflow_actionlint_rejects_is_refused_with_its_message(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    fake = _fake_actionlint(outside_pytest / "bin")
    bridge_env.env["PATH"] = f"{fake}{os.pathsep}{bridge_env.env['PATH']}"

    refused = _lint_push(bridge_env, Pair(bridge_env, spawn_process), outside_pytest, BAD_WORKFLOW)

    assert refused is not None and ".github/workflows/ci.yml:1:1: BAD yaml [fake]" in refused


def test_a_push_with_a_valid_workflow_a_non_workflow_yaml_or_an_unchanged_one_is_not_refused(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    fake = _fake_actionlint(
        outside_pytest / "bin", 'echo called >> "$0.log"; grep -q \'on: \\[push$\' "$@" && exit 1; exit 0'
    )
    bridge_env.env["PATH"] = f"{fake}{os.pathsep}{bridge_env.env['PATH']}"
    bad_elsewhere = {"config/ci.yml": "on: [push\n", ".github/workflows/notes.md": "on: [push\n"}

    refused = _lint_push(bridge_env, Pair(bridge_env, spawn_process), outside_pytest, bad_elsewhere)

    assert refused is None
    assert not (fake / "actionlint.log").exists()


def test_the_workflow_check_does_nothing_with_its_key_off(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    fake = _fake_actionlint(outside_pytest / "bin", "exit 1")
    bridge_env.env["PATH"] = f"{fake}{os.pathsep}{bridge_env.env['PATH']}"

    assert _lint_push(bridge_env, Pair(bridge_env, spawn_process), outside_pytest, BAD_WORKFLOW, on=False) is None


def test_the_workflow_check_passes_when_actionlint_is_missing(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    with mock.patch("shutil.which", return_value=None):
        from bridge.workflow_lint import find_workflow_lint_errors

        web = repo(outside_pytest / "web")
        _commit(web, {".github/workflows/ci.yml": "on: [push\n"}, "change")
        push = map_command_to_targets("git push", str(web))

        assert find_workflow_lint_errors(push) is None


def test_a_renamed_and_edited_workflow_is_checked_inside_the_pushed_github_folder(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, outside_pytest: Path
) -> None:
    fake = _fake_actionlint(outside_pytest / "bin")
    bridge_env.env["PATH"] = f"{fake}{os.pathsep}{bridge_env.env['PATH']}"
    with Path(bridge_env.env["BRIDGE_CONFIG"]).open("a") as config:
        config.write("actionlint_on_push = true\n")
    web = repo(outside_pytest / "web")
    old = "name: old\n" * 20
    _commit(web, {".github/actionlint.yaml": "x: 1\n", ".github/workflows/old.yml": old}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feat/x", "HEAD"], cwd=web, check=True)
    subprocess.run(["git", "mv", ".github/workflows/old.yml", ".github/workflows/new.yml"], cwd=web, check=True)
    _commit(web, {".github/workflows/new.yml": old + "BAD\n"}, "rename and edit")

    refused = _denial(_run_guard(bridge_env, Pair(bridge_env, spawn_process).a, "conv-a", "git push", web))

    assert refused is not None and ".github/workflows/new.yml:21:1: BAD with config" in refused


@pytest.mark.real_clock
def test_the_workflow_check_reads_the_whole_repo_from_a_subfolder_and_passes_a_slow_lint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bridge import workflow_lint

    web = repo(tmp_path / "web")
    _commit(web, {".github/actionlint.yaml": "x: 1\n", ".github/workflows/ci.yml": "BAD\n", "sub/a": "x\n"}, "c")
    fake = _fake_actionlint(tmp_path / "fakebin")
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    from_sub = map_command_to_targets("git push", str(web / "sub"))

    assert workflow_lint.find_workflow_lint_errors(from_sub) == ".github/workflows/ci.yml:1:1: BAD with config [fake]"
    (fake / "actionlint").write_text("#!/bin/sh\nsleep 3; exit 1\n")
    monkeypatch.setattr(workflow_lint, "LINT_TIMEOUT_S", 0.3)
    assert workflow_lint.find_workflow_lint_errors(from_sub) is None
    assert "actionlint took over" in capsys.readouterr().err


def test_a_push_is_refused_only_for_findings_its_base_does_not_have(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bridge.workflow_lint import find_workflow_lint_errors

    web = repo(tmp_path / "web")
    _commit(web, {".github/workflows/ci.yml": "on: push\nBAD old\nBAD old\n"}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=web, check=True)
    monkeypatch.setenv("PATH", f"{_fake_actionlint(tmp_path / 'fakebin')}{os.pathsep}{os.environ['PATH']}")
    push = map_command_to_targets("git push", str(web))

    _commit(web, {".github/workflows/ci.yml": "on: push\nname: x\n\nBAD old\nBAD old\n"}, "old ones moved")
    assert find_workflow_lint_errors(push) is None
    assert "the push's base already has, not refused: 2" in capsys.readouterr().err
    _commit(web, {".github/workflows/ci.yml": "on: push\nBAD old\nBAD new\nBAD old\nBAD old\n"}, "new ones")
    assert find_workflow_lint_errors(push) == (
        ".github/workflows/ci.yml:3:1: BAD new [fake]\n.github/workflows/ci.yml:5:1: BAD old [fake]"
    )
    _commit(web, {".github/workflows/ci.yml": "on: push\n", ".github/workflows/new.yml": "BAD old\n"}, "new file")
    assert find_workflow_lint_errors(push) == ".github/workflows/new.yml:1:1: BAD old [fake]"


@pytest.mark.skipif(shutil.which("actionlint") is None, reason="needs the real actionlint")
def test_real_actionlint_reads_the_pushed_config_for_a_custom_runner_label(tmp_path: Path) -> None:
    from bridge.workflow_lint import find_workflow_lint_errors

    web = repo(tmp_path / "web")
    job = "jobs:\n  a:\n    runs-on: my-box\n    steps:\n      - run: echo hi\n"
    labels = {".github/actionlint.yaml": "self-hosted-runner:\n  labels: [my-box]\n"}
    _commit(web, {**labels, ".github/workflows/ci.yml": "on: push\n" + job}, "c")
    push = map_command_to_targets("git push", str(web))
    assert find_workflow_lint_errors(push) is None
    _commit(web, {".github/workflows/ci.yml": "on: [push\n" + job}, "broken")
    assert "could not parse as YAML" in (find_workflow_lint_errors(push) or "")


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="needs the real actionlint and shellcheck")
@pytest.mark.skipif(shutil.which("actionlint") is None, reason="needs the real actionlint and shellcheck")
def test_real_actionlint_passes_an_old_shellcheck_finding_that_moved_inside_its_script(tmp_path: Path) -> None:
    from bridge.workflow_lint import find_workflow_lint_errors

    web = repo(tmp_path / "web")
    job = "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n"
    _commit(web, {".github/workflows/ci.yml": job + "          echo $HOME\n"}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=web, check=True)
    push = map_command_to_targets("git push", str(web))
    _commit(web, {".github/workflows/ci.yml": job + "          echo hi\n          echo $HOME\n"}, "moved")
    assert find_workflow_lint_errors(push) is None
    _commit(web, {".github/workflows/ci.yml": job + "          echo $HOME\n          echo $PWD\n"}, "new")
    assert "SC2086" in (find_workflow_lint_errors(push) or "")


def test_mac_and_host_versions_match_findings_without_line_numbers_or_scratch_paths() -> None:
    from bridge import gbridge
    from bridge.workflow_lint import map_findings_to_new_errors

    def finding(line: int, message: str) -> dict[str, object]:
        return {"filepath": ".github/workflows/ci.yml", "line": line, "column": 1, "kind": "k", "message": message}

    missing = "open /tmp/x/{}/.github/workflows/w.yml: no such file"
    base = [finding(4, "SC2086:info:3:9: quote it"), finding(5, "script: 1:1: undefined name"),
            finding(9, missing.format("base0")), finding(10, "redefinition of unused 'os' from line 3"),
            finding(11, 'input "x" is defined at line:20, column:5')]  # fmt: skip
    pushed = [finding(6, "SC2086:info:5:9: quote it"), finding(7, "script: 2:1: undefined name"),
              finding(12, missing.format("pushed")), finding(14, "SC2086:info:5:9: quote it"),
              finding(15, "redefinition of unused 'os' from line 8"),
              finding(16, 'input "x" is defined at line:31, column:5')]  # fmt: skip
    expected = ([".github/workflows/ci.yml:14:1: SC2086:info:5:9: quote it [k]"], 5)
    assert map_findings_to_new_errors(pushed, [base]) == gbridge.map_findings_to_new_errors(pushed, [base]) == expected


@pytest.mark.skipif(shutil.which("actionlint") is None, reason="needs the real actionlint")
def test_real_actionlint_keeps_path_ignores_and_skips_a_broken_base_config(tmp_path: Path) -> None:
    from bridge.workflow_lint import find_workflow_lint_errors

    web = repo(tmp_path / "web")
    job = "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
    _commit(web, {".github/actionlint.yaml": "paths: [\n", ".github/workflows/ci.yml": job}, "broken config")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=web, check=True)
    push = map_command_to_targets("git push", str(web))
    ignore_label = "paths:\n  .github/workflows/ci.yml:\n    ignore: ['label \"my-box\" is unknown']\n"
    unknown_label = job.replace("ubuntu-latest", "my-box")
    _commit(web, {".github/actionlint.yaml": ignore_label, ".github/workflows/ci.yml": unknown_label}, "fixed")
    assert find_workflow_lint_errors(push) is None
    _commit(web, {".github/workflows/ci.yml": unknown_label.replace("my-box", "other-box")}, "new finding")
    assert 'label "other-box" is unknown' in (find_workflow_lint_errors(push) or "")


@pytest.mark.real_clock
def test_the_pushed_and_base_lints_share_one_time_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bridge import workflow_lint

    web = repo(tmp_path / "web")
    _commit(web, {".github/workflows/ci.yml": "BAD old\n"}, "base")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=web, check=True)
    _commit(web, {".github/workflows/ci.yml": "BAD old\nBAD new\n"}, "new")
    fake = _fake_actionlint(tmp_path / "fakebin")
    half_a_second_each = FAKE_ACTIONLINT.replace("findings = []", "import time; time.sleep(0.5)\nfindings = []")
    (fake / "actionlint").write_text(half_a_second_each)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(workflow_lint, "LINT_TIMEOUT_S", 0.8)

    assert workflow_lint.find_workflow_lint_errors(map_command_to_targets("git push", str(web))) is None
    assert "actionlint took over" in capsys.readouterr().err


def test_a_shell_fed_a_heredoc_that_feeds_another_shell_is_read_without_looping() -> None:
    nested = "bash <<'A'\nbash <<'B'\n# git push later\nB\nA\n"

    assert map_command_to_targets(nested, "/tmp") == []
