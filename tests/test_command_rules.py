import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest import mock

import pytest

from bridge.classifier import ModelAnswer
from bridge.command_rules import CONFIRMS_LOG, TOOL_CONFIRM_MS, load_command_rules, take_tool_confirm
from bridge.config import Config
from bridge.db import connect
from bridge.gbridge import may_need_guard
from bridge.hooks import handle_pre_tool_use
from bridge.install import convert_event_to_command, list_guard_globs

CONFIG = Config(
    prod_kube_contexts=("acme-prod",), prod_kube_writable_namespaces=("shop",), shadow_filter_key_file="/keys/model"
)
SAVE_ISSUE = "mcp__claude_ai_Linear__save_issue"
REASON = "helm list -n shop shows 1.10.3 running, this installs 1.10.4"
HELM_PROD = "helm upgrade web ./chart --kube-context acme-prod -n shop"


def decide(command: str, config: Config = CONFIG, session: str = "conv-a") -> tuple[str, str]:
    """(refusal, note) of the hook for a shell command."""
    return _decide(
        {"session_id": session, "cwd": "/w", "tool_name": "Bash", "tool_input": {"command": command}}, config
    )


def decide_tool(tool_input: dict[str, object], session: str = "conv-a") -> tuple[str, str]:
    return _decide({"session_id": session, "cwd": "/w", "tool_name": SAVE_ISSUE, "tool_input": tool_input}, CONFIG)


def _decide(payload: dict[str, object], config: Config) -> tuple[str, str]:
    conn = connect(Path(os.environ["BRIDGE_STATE_DIR"]) / "b.db")
    output = handle_pre_tool_use(conn, payload, config)
    reply: dict[str, str] = json.loads(output)["hookSpecificOutput"] if output else {}
    return reply.get("permissionDecisionReason", ""), reply.get("additionalContext", "")


def answer(**noul: float) -> ModelAnswer:
    return ModelAnswer(answers={k: {"noul": v} for k, v in noul.items()}, error=None, latency_ms=200)


def confirms() -> list[dict[str, object]]:
    path = Path(os.environ["BRIDGE_STATE_DIR"]) / CONFIRMS_LOG
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize(
    ("command", "rule"),
    [
        (HELM_PROD, "R24"),
        ("helm install web ./chart --kube-context=acme-prod -n shop", "R24"),
        ("git commit --allow-empty -m 'Re-run CI'", "R25"),
        ("cd /w && git commit -q --allow-empty -m x", "R25"),
        ("agtermctl session restart --target 3", "R33"),
    ],
)
def test_a_pattern_rule_asks_for_a_confirm(command: str, rule: str) -> None:
    refusal, _ = decide(command)

    assert refusal.startswith(f"bridge rule {rule} needs confirmation: ")
    assert f"run the same command again prefixed with BRIDGE_CONFIRM='{rule}: <what you checked" in refusal
    assert refusal.endswith("Your reason is logged for review.")


@pytest.mark.parametrize(
    "command",
    [
        "helm upgrade web ./chart --kube-context test-cluster -n shop",
        "helm --kube-context acme-prod list",
        "git commit -m 'Allow empty names'",
        "agtermctl session list",
        "rg 'helm upgrade' docs",
    ],
)
def test_a_command_no_pattern_rule_names_passes(command: str) -> None:
    assert decide(command) == ("", "")


def test_a_prod_rule_needs_production_contexts_in_the_config() -> None:
    assert decide(HELM_PROD, replace(CONFIG, prod_kube_contexts=()))[0] == ""


def test_a_confirm_with_a_reason_passes_and_is_logged() -> None:
    command = f"BRIDGE_CONFIRM='R24: {REASON}' {HELM_PROD}"

    assert decide(command) == ("", "")
    [entry] = confirms()
    assert {k: entry[k] for k in ("session", "id", "command", "reason")} == {
        "session": "conv-a", "id": "R24", "command": command, "reason": REASON,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("reason", "problem"),
    [
        (f"R25: {REASON}", "the confirm names R25, but the rule to confirm is R24"),
        ("R24: checked, fine", "fewer than 6 words"),
        ("R24: The chart version must not go below the running one: compare with helm list first.", "repeats the rule"),
        (REASON, "names no rule"),
    ],
)
def test_a_confirm_is_refused_for_the_wrong_rule_a_short_reason_or_the_rules_own_words(
    reason: str, problem: str
) -> None:
    refusal, _ = decide(f"BRIDGE_CONFIRM='{reason}' {HELM_PROD}")

    assert problem in refusal and "bridge rule R24 needs confirmation" in refusal
    assert confirms() == []


def test_the_same_reason_twice_in_a_session_is_refused() -> None:
    command = f"BRIDGE_CONFIRM='R24: {REASON}' {HELM_PROD}"
    assert decide(command)[0] == ""

    assert "the one of your previous confirm" in decide(command)[0]
    assert decide(command, session="conv-b")[0] == ""
    assert decide(f"BRIDGE_CONFIRM='R24: helm list -n shop shows 1.10.4, this installs 1.10.5' {HELM_PROD}")[0] == ""


def test_a_tool_rule_asks_for_a_confirm_unless_the_value_is_allowed() -> None:
    refusal, _ = decide_tool({"id": "PROJ-1", "assignee": "Kim"})

    assert refusal.startswith("bridge rule R36 needs confirmation: Assign only to yourself")
    assert "run BRIDGE_CONFIRM='R36: <what you checked and what you found>' true with the Bash tool" in refusal
    assert decide_tool({"id": "PROJ-1", "assignee": "me"}) == ("", "")
    assert decide_tool({"id": "PROJ-1", "title": "Fix the export"}) == ("", "")


def test_a_tool_rules_confirm_covers_one_call_within_ten_minutes() -> None:
    assert decide("BRIDGE_CONFIRM='R36: Kim asked for it in the planning thread today' true") == ("", "")

    assert decide_tool({"id": "PROJ-1", "assignee": "Kim"}, session="conv-b")[0] != ""
    assert decide_tool({"id": "PROJ-1", "assignee": "Kim"}) == ("", "")
    assert decide_tool({"id": "PROJ-1", "assignee": "Kim"})[0] != ""
    assert [e.get("used_by") for e in confirms()] == [None, SAVE_ISSUE]


def test_a_tool_rules_confirm_older_than_ten_minutes_does_not_count() -> None:
    assert decide("BRIDGE_CONFIRM='R36: Kim asked for it in the planning thread today' true") == ("", "")
    path = Path(os.environ["BRIDGE_STATE_DIR"]) / CONFIRMS_LOG
    [entry] = confirms()
    path.write_text(json.dumps({**entry, "at": int(str(entry["at"])) - TOOL_CONFIRM_MS - 1}) + "\n")

    assert decide_tool({"id": "PROJ-1", "assignee": "Kim"})[0] != ""


@pytest.mark.parametrize(
    ("command", "rule", "noul", "refusal"),
    [
        ("cat .env", "R1j", 0.97, "bridge rule R1j: Never read secret values, even filtered. Key names only. (Refused. "
         "To change the rule, ask your lead.)"),
        ("aws ssm put-parameter --name /prod/db --value x; aws ecs update-service --cluster prod", "R4j", 0.9,
         "bridge rule R4j needs confirmation: "),
    ],
)  # fmt: skip
def test_a_rule_the_classifier_answers_yes_to_is_applied(command: str, rule: str, noul: float, refusal: str) -> None:
    with mock.patch("bridge.classifier.call_model", return_value=answer(**{rule: noul})) as call:
        assert decide(command)[0].startswith(refusal)

    [(_, key_file, state, questions, timeout)] = [c.args for c in call.call_args_list]
    assert (key_file, list(questions), timeout) == ("/keys/model", [rule], 1.0)
    assert state == {"command": command.replace("--value x", "--value [secret]")}


@pytest.mark.parametrize(
    ("command", "secret"),
    [
        ("aws secretsmanager put-secret-value --secret-id prod/db --secret-string 'Q7d-k2'", "Q7d-k2"),
        ('aws ssm put-parameter --name /prod/db --value "Q7d k2" --type SecureString', "Q7d k2"),
        ("API_TOKEN=Q7dk2 curl -s localhost:8080/health; printenv", "Q7dk2"),
        ("deploy --api-key=Q7dk2 && echo $API_KEY", "Q7dk2"),
    ],
)
def test_a_secret_in_an_option_or_variable_is_masked_before_the_classifier(command: str, secret: str) -> None:
    with mock.patch("bridge.classifier.call_model", return_value=answer(R1j=0.1, R4j=0.1)) as call:
        decide(command)

    [sent] = [c.args[2]["command"] for c in call.call_args_list]
    assert secret not in sent and "[secret]" in sent


def test_a_confirm_for_one_rule_leaves_the_rest_of_the_command_to_the_others() -> None:
    reason = "R25: The owner asked for a CI re-run on this branch today"
    with mock.patch("bridge.classifier.call_model", return_value=answer(R1j=0.95)):
        refusal, _ = decide(f"BRIDGE_CONFIRM='{reason}' git commit --allow-empty -m x; cat .env")

    assert refusal.startswith("bridge rule R1j: ") and confirms() == []


def test_a_command_meeting_two_confirm_rules_is_told_to_split() -> None:
    reason = "R25: The owner asked for a CI re-run on this branch today"
    refusal, _ = decide(
        f"BRIDGE_CONFIRM='{reason}' git commit --allow-empty -m x && agtermctl session restart --target 3"
    )

    assert "meets rules R25 and R33" in refusal and "run its parts as separate commands" in refusal
    assert "BRIDGE_CONFIRM='R33:" in refusal and confirms() == []


@pytest.mark.parametrize(
    ("command", "rule"),
    [
        ("helm --kube-context acme-prod -n shop upgrade web ./chart", "R24"),
        ("git -C /w commit --allow-empty -m x", "R25"),
        ("git commit -m 'Use --allow-empty to re-run'", None),
        ("git commit --allow-empty-message -m ''", None),
    ],
)
def test_options_between_the_patterns_words_neither_hide_nor_fake_a_hit(command: str, rule: str | None) -> None:
    refusal, _ = decide(command)

    assert refusal.startswith(f"bridge rule {rule} ") if rule else refusal == ""


@pytest.mark.parametrize("command", ["cat < .env", "echo $API_KEY"])
def test_the_prefilter_reads_the_whole_command_text(command: str) -> None:
    with mock.patch("bridge.classifier.call_model", return_value=answer(R1j=0.95)):
        assert decide(command)[0].startswith("bridge rule R1j: ")


def test_parallel_calls_spend_a_tool_confirm_once() -> None:
    assert decide("BRIDGE_CONFIRM='R36: Kim asked for it in the planning thread today' true") == ("", "")

    with ThreadPoolExecutor(4) as pool:
        calls = [pool.submit(take_tool_confirm, "conv-a", "R36", SAVE_ISSUE) for _ in range(4)]
        taken = [call.result() for call in calls]

    assert sorted(taken) == [False, False, False, True]


def test_a_rule_the_classifier_answers_no_to_passes_and_no_prefilter_match_asks_nothing() -> None:
    with mock.patch("bridge.classifier.call_model", return_value=answer(R1j=0.1)) as call:
        assert decide("kubectl --context test-cluster describe secret web") == ("", "")
        assert decide("ls -la") == ("", "")
    assert call.call_count == 1


def test_a_rule_the_classifier_cannot_answer_lets_the_command_run_with_a_note() -> None:
    failed = ModelAnswer(answers=None, error="timeout", latency_ms=1000)
    with mock.patch("bridge.classifier.call_model", return_value=failed):
        refusal, note = decide("printenv GITHUB_TOKEN")

    assert refusal == ""
    assert note == (
        "bridge: rule R1j could not be checked (timeout); the rule: Never read secret values, even filtered. Key "
        "names only."
    )
    assert "R1j not checked: timeout" in (Path(os.environ["BRIDGE_STATE_DIR"]) / "errors.log").read_text()


def test_a_command_quoting_a_customer_is_not_sent_to_the_classifier() -> None:
    with mock.patch("bridge.classifier.call_model") as call:
        _, note = decide("echo 'customer said: my token expired' | grep token")

    assert call.call_count == 0 and "it quotes a customer's words" in note


def test_the_classifier_rules_are_off_without_a_key_file() -> None:
    with mock.patch("bridge.classifier.call_model") as call:
        assert decide("cat .env", replace(CONFIG, shadow_filter_key_file="")) == ("", "")
    assert call.call_count == 0


def test_a_rule_in_code_speaks_before_the_list() -> None:
    refusal, _ = decide("helm upgrade web ./chart --kube-context acme-prod -n other")

    assert "is a production context" in refusal


def test_the_shipped_rules_load_and_a_bad_rule_is_refused(tmp_path: Path) -> None:
    assert [r.id for r in load_command_rules()] == ["R24", "R25", "R33", "R36", "R1j", "R4j"]
    bad = tmp_path / "rules.toml"
    bad.write_text('[[rule]]\nid = "X"\nmatch = ["git $(x)"]\naction = "confirm"\nsays = "s"\n')
    with pytest.raises(ValueError, match="globs may only use"):
        load_command_rules(bad)
    bad.write_text('[[rule]]\nid = "X"\nmatch = ["git x"]\naction = "warn"\nsays = "s"\n')
    with pytest.raises(ValueError, match="action refuse or confirm"):
        load_command_rules(bad)


@pytest.mark.parametrize(
    "command",
    [
        HELM_PROD,
        "git commit --allow-empty -m x",
        "agtermctl session restart --target 3",
        "printenv GITHUB_TOKEN",
        "cat .env",
        "aws ssm put-parameter --name /prod/db --value x",
        "BRIDGE_CONFIRM='R36: Kim asked for it in the planning thread today' true",
    ],
)
def test_both_gates_send_the_rules_commands_to_the_hook(tmp_path: Path, command: str) -> None:
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})

    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=payload,
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    assert done.stdout.strip() == "started"
    assert may_need_guard(list_guard_globs(), command)
