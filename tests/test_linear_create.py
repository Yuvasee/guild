import io
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import VENV_BIN, BridgeEnv

from bridge import gbridge
from bridge.config import map_toml_to_config
from bridge.db import connect
from bridge.hooks import find_text_denial, handle_pre_tool_use
from bridge.install import convert_event_to_command, list_guard_globs
from bridge.leads import Lead, convert_lead_to_role, map_names_to_brief_rules

PREFIX = "mcp__claude_ai_Linear__"
CREATE = f"{PREFIX}CreateIssue"
SAVE = f"{PREFIX}save_issue"
UPDATE = f"{PREFIX}UpdateIssue"
BULK = f"{PREFIX}BulkUpdateIssue"
UUID = "-".join(("a" * 8, "b" * 4, "4" + "c" * 3, "8" + "d" * 3, "e" * 12))
NEED_BOTH = "a new Linear issue needs a status and its basis"
OWNER_WORDS = "The owner approved this."
GOOD_SAVE: dict[str, object] = {"title": "Bug", "team": "PROJ", "state": "Todo", "description": "Basis: Q#4"}
GOOD_CREATE: dict[str, object] = {
    "title": "Bug", "team": {"key": "PROJ"}, "state": {"type": "unstarted"}, "description": "Basis: Q#4",
}  # fmt: skip
ON = map_toml_to_config({"linear_require_status_and_basis": True, "autonomy": {"new_issue": "alone"}})


def _denial(tool: str, tool_input: dict[str, object], config: Any) -> str:
    payload: dict[str, object] = {"session_id": "conv-t", "cwd": "/w", "tool_name": tool, "tool_input": tool_input}
    return find_text_denial(None, payload, config)


def _run_shell_guard(bridge_env: BridgeEnv, tmp_path: Path, tool: str, tool_input: dict[str, object]) -> str:
    guard = convert_event_to_command(str(VENV_BIN / "bridge-hook"), "PreToolUse")
    payload = json.dumps({"session_id": "conv-t", "cwd": str(tmp_path), "tool_name": tool, "tool_input": tool_input})
    done = subprocess.run(
        ["/bin/sh", "-c", guard], input=payload, env=bridge_env.env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize(
    ("tool", "tool_input", "refusal"),
    [
        (CREATE, {**GOOD_CREATE, "title": "🤖 Claude: Bug"}, "never at the start of a PR, issue or commit title"),
        (UPDATE, {"issue": {"id": UUID}, "title": "🤖 Claude: Bug"}, "issue or commit title"),
        (BULK, {"issues": [{"id": UUID}], "title": [{"type": "prepend", "value": "🤖 "}]}, "issue or commit title"),
        (CREATE, {**GOOD_CREATE, "description": None}, "no new Linear issue without the owner's OK"),
        (CREATE, {**GOOD_CREATE, "description": OWNER_WORDS + " Basis: Q#4"}, "bridge:"),
        (UPDATE, {"issue": {"id": UUID}, "description": OWNER_WORDS}, "bridge:"),
        (UPDATE, {"issue": {"id": UUID}, "description": [{"type": "replace", "value": OWNER_WORDS}]}, "bridge:"),
        (UPDATE, {"issue": {"id": UUID}, "description": [{"type": "patch", "value": f"+{OWNER_WORDS}"}]}, "bridge:"),
        (f"{PREFIX}PostComment", {"body": OWNER_WORDS, "target": {"type": "Issue", "id": UUID}}, "bridge:"),
        (f"{PREFIX}EditComment", {"body": OWNER_WORDS, "comment": {"id": UUID}}, "bridge:"),
    ],
)  # fmt: skip
def test_the_installed_hook_checks_the_new_linear_tools(
    bridge_env: BridgeEnv, tmp_path: Path, tool: str, tool_input: dict[str, object], refusal: str
) -> None:
    output = _run_shell_guard(bridge_env, tmp_path, tool, tool_input)

    assert refusal in json.loads(output or "{}").get("hookSpecificOutput", {}).get("permissionDecisionReason", "")


def test_an_update_by_a_new_tool_is_not_a_create_and_removed_patch_lines_are_not_new_words() -> None:
    config = map_toml_to_config({"linear_require_project": True, "linear_require_status_and_basis": True})

    assert _denial(UPDATE, {"issue": {"id": UUID}, "description": "Export fails"}, config) == ""
    assert _denial(BULK, {"issues": [{"id": UUID}], "state": {"type": "triage"}}, config) == ""
    removed = [{"type": "patch", "value": f"@@\n-{OWNER_WORDS}\n+Export fails"}]
    assert _denial(UPDATE, {"issue": {"id": UUID}, "description": removed}, config) == ""


def test_a_create_by_the_new_tool_needs_a_project_under_that_key() -> None:
    config = map_toml_to_config({"linear_require_project": True, "autonomy": {"new_issue": "alone"}})

    assert "needs a project" in _denial(CREATE, GOOD_CREATE, config)
    assert _denial(CREATE, {**GOOD_CREATE, "project": {"id": UUID}}, config) == ""


@pytest.mark.parametrize(
    ("tool", "state", "is_refused"),
    [
        (SAVE, None, True), (SAVE, "", True), (SAVE, "Triage", True), (SAVE, "triage", True),
        (SAVE, "Todo", False), (SAVE, "Backlog", False), (SAVE, UUID, False),
        (CREATE, None, True), (CREATE, {"type": "triage"}, True), (CREATE, {"name": "Triage"}, True),
        (CREATE, {"type": "unstarted"}, False), (CREATE, {"type": "backlog"}, False), (CREATE, {"id": UUID}, False),
        (CREATE, {"name": "Todo"}, False),
    ],
)  # fmt: skip
def test_with_the_key_on_a_create_needs_a_status_that_is_not_triage(tool: str, state: object, is_refused: bool) -> None:
    tool_input = {**(GOOD_SAVE if tool == SAVE else GOOD_CREATE), "state": state}

    denial = _denial(tool, tool_input, ON)

    assert (NEED_BOTH in denial) == is_refused
    assert denial == "" or ("Give state Todo" in denial and "otherwise Backlog" in denial)


def test_with_the_key_on_a_create_needs_its_basis_even_when_new_issue_is_alone() -> None:
    assert NEED_BOTH in _denial(SAVE, {**GOOD_SAVE, "description": "Export fails"}, ON)
    assert NEED_BOTH in _denial(CREATE, {**GOOD_CREATE, "description": None}, ON)
    assert _denial(SAVE, {"id": "PROJ-1", "state": "Triage"}, ON) == ""


def test_the_status_check_is_off_by_default() -> None:
    config = map_toml_to_config({})

    assert config.linear_require_status_and_basis is False
    assert _denial(CREATE, {**GOOD_CREATE, "state": None}, config) == ""
    assert _denial(SAVE, {**GOOD_SAVE, "state": "Triage"}, config) == ""


@pytest.mark.parametrize("tool", [CREATE, UPDATE, BULK])
def test_an_assignee_given_to_a_new_tool_asks_for_the_confirm(bridge_env: BridgeEnv, tool: str) -> None:
    config = map_toml_to_config({"autonomy": {"new_issue": "alone"}})
    conn = connect(bridge_env.state_dir / "b.db")
    payload: dict[str, object] = {"session_id": "conv-t", "cwd": "/w", "tool_name": tool}

    assigned = handle_pre_tool_use(conn, {**payload, "tool_input": {"assignee": {"id": UUID}}}, config)
    cleared = handle_pre_tool_use(conn, {**payload, "tool_input": {"assignee": None}}, config)

    assert "R36" in assigned
    assert cleared == ""


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        (CREATE, GOOD_CREATE),
        (BULK, {"issues": [{"id": UUID}], "title": [{"type": "set", "value": "🤖 Claude: Bug"}]}),
        (UPDATE, {"issue": {"id": UUID}, "assignee": {"id": UUID}}),
    ],
)
def test_a_host_worker_sends_the_new_tools_whole_to_the_mac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, tool_input: dict[str, object]
) -> None:
    (tmp_path / gbridge.GLOBS_FILE).write_text(json.dumps(list_guard_globs()))
    sent: list[dict[str, Any]] = []

    def fake_post(home: Path, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        sent.append(body)
        return {"checked": True, "output": ""}

    payload = {"session_id": "conv-h", "cwd": "/h", "tool_name": tool, "tool_input": tool_input}
    monkeypatch.setattr(gbridge, "post", fake_post)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    gbridge.run_guard(tmp_path)

    assert [body["payload"]["tool_input"] for body in sent] == [tool_input]


def test_the_rule_is_in_the_lead_and_worker_texts_only_with_the_key_on() -> None:
    off = map_toml_to_config({"owner_name": "Theo"})
    on = replace(off, linear_require_status_and_basis=True)
    lead = Lead(
        name="web", display_name="Web", scope="the web app", linear_refs=(), tint="", alias=None, surface=None,
        previous_handle=None, previous_handle_explicit=False, previous_tab_name=None, previous_workspace=None,
        previous_context=None, created_at=0, retired_at=None, label=None,
    )  # fmt: skip
    line = "Todo when Theo said to do it, otherwise Backlog"

    assert line in convert_lead_to_role(lead, on) and line in map_names_to_brief_rules(["web"], on)
    assert line not in convert_lead_to_role(lead, off) and line not in map_names_to_brief_rules(["web"], off)
