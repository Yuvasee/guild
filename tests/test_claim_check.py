import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from conftest import VENV_BIN, BridgeEnv, SpawnProcess
from test_leads import Team

from bridge import claim_check
from bridge.agent_prefix import LINEAR_WRITE_TOOLS
from bridge.claim_check import find_state_claim_problems, read_live_sha
from bridge.config import Config
from bridge.install import convert_event_to_command, install_hooks
from bridge.review_doc_check import find_unsourced_owner_words
from bridge.title_guard import find_unsourced_owner_refusal

SHORT = {"web": "acme/web"}


def problems(text: str, prs: dict[str, str] | None = None, live: str | None = "f895d42fd63c") -> list[str]:
    urls = {"https://sb-1.example/app": "200", "https://sb-2.example/": "502"}
    return find_state_claim_problems(
        text,
        SHORT,
        read_pr_state=lambda repo, n, timeout_s: (prs or {}).get(f"{repo}#{n}", "OPEN"),
        read_live=lambda: live,
        read_url=lambda url: urls.get(url, "nothing (URLError)"),
    )


def test_a_pr_called_merged_is_read_on_github_in_each_spelling() -> None:
    (url,) = problems("Merged https://github.com/acme/web/pull/2232 and deployed")
    assert url == "acme/web#2232 is called merged, but GitHub says OPEN (gh pr view)"
    assert len(problems("acme/web#2225 merged. web#7 merged.")) == 2
    assert problems("web#7 merged", {"acme/web#7": "MERGED"}) == []
    assert problems("web#7 is not merged yet; merges once web#8 is merged") == []
    assert problems("#2232 merged") == [], "a lone #N is no PR: asks and messages are numbered too"


def test_a_bridge_commit_called_live_matches_the_live_release() -> None:
    (wrong,) = problems("bridge a9d4726 is live")
    assert "a9d4726 is called live or deployed, but the live release is f895d42fd63c" in wrong
    assert problems("deployed bridge f895d42 (was a9d4726)") == []
    assert problems("web 1234abc deployed to the sandbox") == [], "another repo's commit is not bridge's"
    assert problems("bridge a9d4726 is live", live=None) == [], "no release to read: nothing is checked"


def test_read_live_sha_reads_the_release_folder_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert read_live_sha() is None
    release = tmp_path / ".local/share/bridge/releases/20261129T132037Z-f895d42fd63c/bridge"
    release.mkdir(parents=True)
    (tmp_path / ".local/share/bridge/current").symlink_to(release)
    assert read_live_sha() == "f895d42fd63c"


def test_a_chart_called_applied_carries_its_record_on_the_line() -> None:
    (bare,) = problems("Alarm fix: helm chart applied to prod")
    assert "calls a chart applied or installed with nothing to check it by" in bare
    assert problems("chart applied: helm history agent -n mon shows rev 12") == []
    assert problems("chart installed, log at /var/log/deploy/agent.log") == []
    assert problems("chart applied https://ci.example/runs/9") == []
    assert problems("migration applied") == [], "only a chart's apply is checked"


def test_a_url_called_ready_answers_200_now() -> None:
    assert problems("sandbox ready: https://sb-1.example/app.") == []
    (down,) = problems("sandbox https://sb-2.example/ ready for review")
    assert down == "https://sb-2.example/ is called ready, but answered 502 to one GET just now"
    assert problems("PR https://github.com/acme/web/pull/5 ready for review") == []
    assert problems("https://sb-2.example/ not ready yet") == []
    assert problems("ready to merge") == []


def test_ready_for_manual_test_lists_the_owners_asks_with_where_each_is() -> None:
    (none,) = problems("sandbox https://sb-1.example/app ready for manual test")
    assert "names none of the owner's asks it covers" in none
    (nowhere,) = problems("Ready for manual test: Q#935 multi-run export")
    assert "'Ready for manual test: Q#935 multi-run export' names an ask with no place to test it" in nowhere
    covered = "ready for manual test: https://sb-1.example/app\n- Q#935 export: https://sb-1.example/app/export\n"
    assert problems(covered + "- ask #496: ~/projects/web/report.md") == []


def test_url_status_reads_one_get() -> None:
    assert claim_check.read_url_status("http://127.0.0.1:9/").startswith("nothing")


@pytest.mark.parametrize(
    "text",
    [
        "Only admins manage API keys: Sam decided this.",
        "Approved by sam on the call.",
        "Sam wants the export split.",
        "Это Sam решил.",
        "Sam's answer is to drop the retry.",
        "Per Sam\u2019s rule, only designed screens ship.",
    ],
)
def test_words_put_in_the_owners_mouth_without_a_source_are_found(text: str) -> None:
    assert find_unsourced_owner_words(f"Context first. {text}", ["Sam", "sam-gh"]) == [text]


@pytest.mark.parametrize(
    "text",
    [
        "Sam decided this (Q#882).",
        "Sam approved it in message #24238.",
        "Sam said “admins only”.",
        "Covers Sam's asks one and two.",
        "Sam's answer (Q#882): drop the retry.",
        "Group 1 waits for Sam's OK.",
        "List them in Sam's order.",
        "Sam's laptop is asleep.",
        "Ask Sam through the assistant.",
        "Samuel decided this.",
        "We decided to retry twice.",
    ],
)
def test_sourced_or_other_sentences_pass(text: str) -> None:
    assert find_unsourced_owner_words(text, ["Sam"]) == []


def _owner(bridge_env: BridgeEnv) -> None:
    config = bridge_env.root / "config.toml"
    config.write_text(config.read_text() + 'owner_name = "Sam"\n')


def _guard(bridge_env: BridgeEnv, cwd: Path, tool: str, tool_input: Mapping[str, object]) -> str:
    guard = convert_event_to_command(str(VENV_BIN / "bridge-hook"), "PreToolUse")
    payload = json.dumps({"session_id": "conv-t", "cwd": str(cwd), "tool_name": tool, "tool_input": tool_input})
    done = subprocess.run(
        ["/bin/sh", "-c", guard], input=payload, env=bridge_env.env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_the_hook_refuses_unsourced_owner_words_on_github_and_linear(bridge_env: BridgeEnv, tmp_path: Path) -> None:
    _owner(bridge_env)
    body = tmp_path / "body.md"
    body.write_text("Context.\n\nSam approved the new limit.\n")
    refused = [
        ("Bash", {"command": "gh issue comment 7 -R acme/web --body 'Sam decided: admins only.'"}),
        ("Bash", {"command": f"gh pr edit 7 -R acme/web --body-file {body}"}),
        ("Bash", {"command": "gh api repos/acme/web/issues/7/comments -f body='Sam wants it'"}),
        ("mcp__claude_ai_Linear__save_comment", {"issueId": "ABC-1", "body": "Sam approved this."}),
        (
            "mcp__claude_ai_Linear__save_issue",
            {"id": "ABC-2", "title": "Keys", "description": "Sam decided admins only."},
        ),
    ]
    for tool, tool_input in refused:
        output = json.loads(_guard(bridge_env, tmp_path, tool, tool_input))["hookSpecificOutput"]
        assert output["permissionDecision"] == "deny", tool_input
        assert "puts words in Sam's mouth with no source" in output["permissionDecisionReason"]
    passed = [
        ("Bash", {"command": "gh issue comment 7 -R acme/web --body 'Sam decided: admins only (Q#882).'"}),
        ("mcp__claude_ai_Linear__save_comment", {"issueId": "ABC-1", "body": "Sam said “ship it”."}),
    ]
    for tool, tool_input in passed:
        assert _guard(bridge_env, tmp_path, tool, tool_input) == "", tool_input


def test_install_hooks_matches_both_linear_writes(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    install_hooks(settings, "/home/u/.local/bin/bridge-hook")
    matcher = json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["matcher"]
    assert matcher.endswith("|".join(LINEAR_WRITE_TOOLS))
    assert matcher.endswith("mcp__claude_ai_Linear__EditComment") and "__save_comment|" in matcher


def test_claims_and_briefs_are_refused_at_the_cli(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    _owner(bridge_env)
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    assert (
        team.guild("ask", "add", "alex", "--summary", "One line", "--words", "Fix the alarms", pid=team.b).returncode
        == 0
    )
    assert team.guild("ask", "start", "1", pid=team.a).returncode == 0

    claim = team.guild("ask", "done", "1", "--claim", "Alarm fix chart applied to prod", pid=team.a)
    assert claim.returncode == 2 and "calls a chart applied or installed" in claim.stderr
    post = bridge_env.cli("post", "done", "Sandbox ready for manual test", pid=team.a)
    assert post.returncode == 2 and "names none of the owner's asks it covers" in post.stderr
    env = dict(bridge_env.env, CLAUDE_PID=str(team.a), AGTERM_SESSION_ID="TAB-A")
    worker = subprocess.run(
        [str(VENV_BIN / "guild"), "worker", "Export retry", "--prompt", "Sam approved the plan; build it.",
         "--model", "opus"],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    assert worker.returncode == 2 and "puts words in Sam's mouth" in worker.stderr
    relayed = bridge_env.cli("send", "alex", "Sam's answer is to drop the retry.", pid=team.b)
    assert relayed.returncode == 0 and "puts words in Sam's mouth" in relayed.stderr
    sourced = bridge_env.cli("send", "alex", "Sam's answer (Q#882) is to drop the retry.", pid=team.b)
    assert sourced.returncode == 0 and "mouth" not in sourced.stderr
    with bridge_env.connect() as db:
        assert db.execute("SELECT state FROM asks WHERE id = 1").fetchone()[0] == "in_progress"
    with bridge_env.connect() as db:
        db.execute(
            "INSERT INTO review_prs (ref, repo, number, title, url, draft, head, head_oid, base, loc, updated_at, "
            "first_seen_at, fetched_at) VALUES ('pr:Acme/web#12', 'Acme/web', 12, 'T', "
            "'https://github.com/Acme/web/pull/12', 0, 'dev/x', 'a1', 'main', 400, '', 1, 1)"
        )
    no_doc = team.guild(
        "ask", "done", "1", "--claim", "Built in https://github.com/Acme/web/pull/12, review doc registered",
        pid=team.a,
    )  # fmt: skip
    assert no_doc.returncode == 2 and "Acme/web#12 has none" in no_doc.stderr, "a doc called registered must exist"
    warned = team.guild("ask", "done", "1", "--claim", "REPRODUCED the retry bug on abc1234", pid=team.a)
    assert warned.returncode == 0 and "cites no log path or URL" in warned.stderr


def test_a_sentence_naming_more_than_one_pr_or_commit_is_left_unchecked() -> None:
    assert problems("web#1 merged, web#2 still in review", {"acme/web#1": "MERGED"}) == []
    assert problems("web#1 merged and web#2 is not merged yet") == []
    assert problems("bridge a9d4726 is live (previously f895d42)") == []


def test_one_pr_is_looked_up_once_whatever_its_spelling() -> None:
    asked: list[str] = []
    find_state_claim_problems(
        "web#1 merged. acme/web#1 merged. https://github.com/acme/web/pull/1 merged.",
        SHORT,
        read_pr_state=lambda repo, n, timeout_s: asked.append(f"{repo}#{n}") or "MERGED",
    )
    assert asked == ["acme/web#1"]


def test_github_lookups_that_fail_or_run_out_of_time_let_the_claim_through(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def outage(repo: str, n: int, timeout_s: float) -> str | None:
        return None

    assert find_state_claim_problems("web#1 merged.", SHORT, read_pr_state=outage) == []
    assert "web#1 not verified" in capsys.readouterr().err
    monkeypatch.setattr(claim_check, "_GH_BUDGET_S", 0.0)
    assert find_state_claim_problems("web#2 merged.", SHORT, read_pr_state=lambda repo, n, timeout_s: "OPEN") == []
    assert "web#2 not verified" in capsys.readouterr().err


def test_ready_is_checked_only_for_one_url_said_plainly() -> None:
    assert problems("Ready: https://sb-1.example/app. Not ready: https://sb-2.example/") == []
    assert problems("Ready at https://sb-1.example/app and https://sb-2.example/") == []
    assert problems("Ready at http://[::1]:9/")[0].startswith("http://[::1]:9/ is called ready")


def test_every_line_naming_an_ask_needs_a_place_once_ready_for_manual_test() -> None:
    (apart,) = problems("Ready for manual test.\n\nQ#935 export across runs.")
    assert apart.startswith("'Q#935 export across runs.' names an ask with no place to test it")
    (pending,) = problems("Ready for manual test: Q#1 at ./report.html\nQ#2 is still pending")
    assert pending.startswith("'Q#2 is still pending' names an ask")
    assert problems("Q#2 is still pending") == []


def test_a_manual_test_not_yet_ready_needs_no_asks() -> None:
    assert problems("Tests pass; sandbox is not ready for manual test") == []
    assert problems("Once ready for manual test, send the URL") == []


def test_a_short_or_quoted_path_is_a_place() -> None:
    assert problems("Ready for manual test: Q#1 at ./report.html") == []
    assert problems("Ready for manual test: Q#1 at `/tmp/report.html`") == []


@pytest.mark.parametrize(
    "text",
    [
        "I asked Sam to review this.",
        "Sam has not approved this.",
        "Once Sam approves, deploy this.",
        "Has Sam said?",
        "Once approved by Sam, deploy it.",
        "It has not yet been approved by Sam.",
    ],
)
def test_requests_to_the_owner_and_pending_approvals_pass(text: str) -> None:
    assert find_unsourced_owner_words(text, ["Sam"]) == []


def test_a_wrapped_sentence_is_read_whole() -> None:
    assert find_unsourced_owner_words("Sam\napproved the new limit.", ["Sam"]) == ["Sam approved the new limit."]
    assert find_unsourced_owner_words("Sam approved the new limit\n(message #24238).", ["Sam"]) == []
    assert find_unsourced_owner_words("- Sam approved it\n- Q#5 is the export", ["Sam"]) == ["- Sam approved it"]


def test_review_bodies_and_raw_fields_starting_with_at_are_read() -> None:
    config = Config(owner_name="Sam")
    for command in (
        "gh pr review 7 --comment --body 'Sam approved this.'",
        "gh pr review 7 -r --body 'Sam wants this changed.'",
        "gh pr review 7 -a -b 'Sam approved this.'",
        "gh api repos/acme/web/issues/7/comments -f body='@Sam approved the plan.'",
    ):
        assert find_unsourced_owner_refusal(config, "Bash", {"command": command}, None), command
    assert (
        find_unsourced_owner_refusal(
            config, "Bash", {"command": "gh api repos/acme/web/issues/7/comments -F body=@notes.md"}, None
        )
        is None
    )


def test_post_links_and_ask_count_as_the_titles_line(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    down = bridge_env.cli("post", "done", "Sandbox ready", "--link", "Sandbox=http://127.0.0.1:9/app", pid=team.a)
    assert down.returncode == 2 and "http://127.0.0.1:9/app is called ready, but answered nothing" in down.stderr
    assert (
        team.guild("ask", "add", "alex", "--summary", "One line", "--words", "Fix the alarms", pid=team.b).returncode
        == 0
    )
    covered = bridge_env.cli(
        "post",
        "done",
        "Export ready for manual test",
        "--ask",
        "1",
        "--link",
        "PR=https://github.com/acme/web/pull/5",
        pid=team.a,
    )
    assert "names none of the owner's asks" not in covered.stderr and "no place to test" not in covered.stderr


def test_a_titles_links_and_ask_belong_to_the_whole_title() -> None:
    def titled(title: str, attached: list[str]) -> list[str]:
        return find_state_claim_problems(
            "", SHORT, title=title, attached=attached, read_url=lambda url: "200" if "sb-1" in url else "503"
        )

    (down,) = titled("Sandbox ready.", ["https://sb-2.example/"])
    assert down.startswith("https://sb-2.example/ is called ready, but answered 503")
    assert titled("Ready for manual test: Q#1.", ["https://sb-1.example/app"]) == []
    assert titled("Export ready for manual test.", ["ask #1", "https://sb-1.example/app"]) == []


def test_a_wrapped_line_keeps_its_sentences_hedge_and_record() -> None:
    assert problems("Once checks pass and\nweb#1 is merged, deploy it.") == []
    assert problems("The sandbox is not\nready: https://sb-2.example/") == []
    assert problems("Chart installed:\nhelm status app -n staging.") == []
    assert len(problems("- web#1 merged\n- web#2 merged")) == 2, "list items stay apart"


@pytest.mark.parametrize(
    "text",
    [
        "Tell Sam I approved the patch.",
        "I told Sam I approved the change.",
        "Sam не одобрил это.",
        "Если Sam одобрил это, продолжай.",
        "Когда Sam решил, мы начали.",
    ],
)
def test_another_speaker_and_russian_hedges_pass(text: str) -> None:
    assert find_unsourced_owner_words(text, ["Sam"]) == []


@pytest.mark.parametrize(
    "text", ["Sam decided that members will manage their own API keys.", "Sam approved the design after review."]
)
def test_a_hedge_after_the_verb_does_not_hide_the_attribution(text: str) -> None:
    assert find_unsourced_owner_words(text, ["Sam"]) == [text]


def test_auxiliaries_between_the_owner_and_the_verb_still_attribute() -> None:
    assert find_unsourced_owner_words("Sam has already approved it.", ["Sam"]) == ["Sam has already approved it."]
    assert find_unsourced_owner_words("Sam уже решил.", ["Sam"]) == ["Sam уже решил."]


def test_reproduced_claim_needs_a_path_or_url() -> None:
    from bridge.claim_check import find_reproduced_without_log

    assert find_reproduced_without_log("REPRODUCED on abc1234")
    assert not find_reproduced_without_log("REPRODUCED, output in /var/log/run1.txt")
    assert not find_reproduced_without_log("REPRODUCED (~/logs/a.txt)")
    assert not find_reproduced_without_log("REPRODUCED, see https://example.org/run/3")
    assert not find_reproduced_without_log("OBSERVED in the pod spec")
