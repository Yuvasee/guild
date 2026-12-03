import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from bridge.config import map_toml_to_config
from bridge.hooks import find_text_denial

GATE = Path(__file__).parent.parent / "scripts" / "leak-gate.py"


def make_checkout(root: Path, repo: str, lists: Path | None) -> Path:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    git = ["git", "-C", str(root)]
    subprocess.run([*git, "remote", "add", "origin", f"https://github.com/{repo}.git"], check=True)
    (root / "scripts").mkdir()
    shutil.copy(GATE, root / "scripts" / "leak-gate.py")
    if lists:
        subprocess.run([*git, "config", "guild.leakDir", str(lists)], check=True)
    return root


@pytest.fixture
def gated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("GUILD_LEAK_DIR", raising=False)
    lists = tmp_path / "lists"
    lists.mkdir()
    (lists / "denylist.txt").write_text("acmecorp\n")
    return make_checkout(tmp_path / "gated", "acme/gated", lists)


def check(command: str, cwd: Path, conn: sqlite3.Connection | None = None) -> str:
    payload: dict[str, object] = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
    decision = find_text_denial(conn, payload, map_toml_to_config({}))
    return json.loads(decision)["hookSpecificOutput"]["permissionDecisionReason"] if decision else ""


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title 'Fix export' --body 'AcmeCorp uploads failed'",
        "gh pr create -t 'AcmeCorp export' -b body",
        "gh pr edit 7 --body '## AcmeCorp'",
        "gh pr comment 7 -bAcmeCorp",
        "gh pr review 7 -a -b AcmeCorp",
        "gh issue create -t Bug -b AcmeCorp",
        "gh issue comment 3 --body AcmeCorp",
        "gh release create v1 --notes AcmeCorp",
        "gh api repos/acme/gated/issues/7/comments -f body=AcmeCorp",
        "gh --hostname github.com api repos/acme/gated/issues/7/comments -f body=AcmeCorp",
        "gh api -X PATCH 'repos/{owner}/{repo}/pulls/7' -f title=AcmeCorp",
        "gh pr create -t x -b \"$(cat <<'EOF'\nuses `AcmeCorp`\nEOF\n)\"",
    ],
)
def test_a_refused_word_stops_the_gh_command_without_being_repeated(gated: Path, command: str) -> None:
    refusal = check(command, gated)
    assert "a private word" in refusal and "acmecorp" not in refusal.casefold(), refusal


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title 'Fix export' --body '## Before\nUploads failed.'",
        "gh pr create --fill",
        "gh pr view 7 --json body",
        "gh api repos/acme/gated/pulls/7 --jq .body",
        "gh pr create -t x -b \"$(cat <<'EOF'\nuses `retry`\nEOF\n)\"",
    ],
)
def test_clean_text_and_reads_pass(gated: Path, command: str) -> None:
    assert check(command, gated) == ""


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create -t x --body-file body.md",
        "gh api repos/acme/gated/issues/7/comments -F body=@body.md",
        "gh api repos/acme/gated/issues/7/comments --input body.md",
    ],
)
def test_a_body_file_is_read(gated: Path, command: str) -> None:
    (gated / "body.md").write_text("Fine.\nAcmeCorp.\n")
    assert "line 2: a private word" in check(command, gated)
    (gated / "body.md").write_text("Fine.\n")
    assert check(command, gated) == ""


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create -t x --body-file -",
        "gh pr create -t x --body-file missing.md",
        'gh pr comment 7 --body "$TEXT"',
        "gh api repos/acme/gated/pulls --input -",
        "echo AcmeCorp > b.md && gh pr create -t x -F b.md",
    ],
)
def test_text_that_cannot_be_read_is_refused(gated: Path, command: str) -> None:
    assert "cannot be read" in check(command, gated)


def test_a_builtin_pattern_is_named_by_kind_only(gated: Path) -> None:
    address = ".".join(["10"] * 4)
    refusal = check(f"gh pr comment 7 -b 'at {address}'", gated)
    assert "pattern ipv4" in refusal and address not in refusal, refusal


def test_a_repo_without_a_configured_gate_is_untouched(gated: Path, tmp_path: Path) -> None:
    other = make_checkout(tmp_path / "other", "acme/other", None)
    assert check("gh pr comment 7 -b AcmeCorp", other) == ""
    assert check('gh pr comment 7 -b "$TEXT"', other) == ""
    assert check("gh pr comment 7 -R acme/other -b AcmeCorp", gated) == ""


@pytest.mark.parametrize(
    "command",
    [
        "gh pr comment 7 -R acme/gated -b AcmeCorp",
        "gh --repo=Acme/Gated issue comment 7 -b AcmeCorp",
        "GH_REPO=acme/gated gh pr comment 7 -b AcmeCorp",
        "gh pr comment https://github.com/acme/gated/pull/7 -b AcmeCorp",
        "gh api repos/acme/gated/issues/7/comments -f body=AcmeCorp",
    ],
)
def test_the_named_repo_is_checked_by_its_known_checkout(gated: Path, tmp_path: Path, command: str) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE instances (repo TEXT, repo_root TEXT, last_observed_at INTEGER)")
    conn.execute("INSERT INTO instances VALUES ('acme/gated', ?, 1)", (str(gated),))
    assert "a private word" in check(command, tmp_path, conn)


def test_a_json_input_is_checked_as_github_stores_it(gated: Path) -> None:
    (gated / "body.json").write_text('{"comments": [{"body": "Fine.\\n\\u0041cmeCorp."}]}')
    assert "input line 2: a private word" in check("gh api repos/acme/gated/pulls/7/reviews --input body.json", gated)
