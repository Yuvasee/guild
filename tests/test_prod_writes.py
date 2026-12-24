import io
import json
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from unittest.mock import Mock

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_leads import Team

from bridge import hooks
from bridge.board import MessageStateError, Party, Recipient, send_message
from bridge.config import Config, map_toml_to_config
from bridge.db import connect, map_ms_to_local_time, transaction
from bridge.feed import (
    COMMAND_OPTIONS,
    TO_ASSISTANT,
    WAIVER_MS,
    WORKER_REPORT,
    add_post,
    answer_post,
    reply_on_card,
)
from bridge.gbridge import may_need_guard
from bridge.hooks import find_rule_refusal, handle_pre_tool_use
from bridge.install import convert_event_to_command, list_guard_globs

PROD = Config(
    prod_kube_contexts=("acme-prod",),
    prod_kube_writable_namespaces=("staging", "pr-*"),
    assistant_handle="aide",
    owner_name="sam",
)

WRITABLE = [
    "kubectl --context acme-prod -n staging delete pod web-1",
    "kubectl --context acme-prod -n staging delete pods web-1 web-2 --grace-period 0",
    "kubectl --context acme-prod -n staging delete -- pod web",
    "kubectl --context acme-prod --namespace pr-12 rollout restart deployment/web",
    "kubectl --context acme-prod -n staging rollout restart deploy web",
    "kubectl --context acme-prod -n staging rollout undo deployments.apps web --to-revision 3",
    "kubectl --context acme-prod -n staging rollout restart statefulset/db daemonset.apps/agent",
    "kubectl --context acme-prod -nstaging scale deploy web --replicas=0",
    "kubectl --context acme-prod -n staging scale deploy/web --replicas 2",
    "kubectl --context acme-prod -n staging set image deployment/web app=registry.io/web:2",
    "kubectl --context acme-prod -n staging set env deploy/web --containers app LOG=debug OLD-",
    "kubectl --context acme-prod -n staging set resources deployment/web --containers app --limits cpu=200m",
    "kubectl --context acme-prod --namespace=staging apply -f web.yaml",
    "kubectl --context acme-prod -n staging apply -f a.yaml -f b.yaml",
    "kubectl --context acme-prod -n staging apply -f k8s/deploy.yaml -f k8s/service.yaml",
    "kubectl --context acme-prod -n=pr-7 apply --filename=k8s/x.yaml",
    "helm upgrade web ./chart --kube-context acme-prod -n pr-12",
    "helm upgrade --install web ./chart --kube-context acme-prod --namespace staging",
    "helm --kube-context acme-prod -n staging rollback web 3",
]
NOT_WRITABLE = [
    "kubectl --context acme-prod delete pod web-1",
    "kubectl --context acme-prod -n shop delete pod web-1",
    "kubectl --context acme-prod -n staging -n shop delete pod web-1",
    'kubectl --context acme-prod -n "$NS" delete pod web-1',
    "kubectl --context acme-prod -n pr-$N delete pod web-1",
    "kubectl --context acme-prod -n staging delete pod web-1 -A",
    "kubectl --context acme-prod -An staging delete pods --all",
    "kubectl --context acme-prod -n staging delete pods --all --all-namespaces",
    "kubectl --context acme-prod -n staging delete namespace pr-3",
    "kubectl --context acme-prod -n staging create ns pr-4",
    "kubectl --context acme-prod -n staging label node/ip-10-0-0-1 x=y",
    "kubectl --context acme-prod -n staging delete clusterrolebinding admin",
    "kubectl --context acme-prod -n staging delete clusterissuers.cert-manager.io le",
    "kubectl --context acme-prod -n staging delete crd widgets.acme.io",
    "kubectl --context acme-prod -n staging patch pv data -p '{}'",
    "kubectl --context acme-prod -n staging delete pod,storageclass web",
    "kubectl --context acme-prod -n staging drain ip-10-0-0-1",
    "kubectl --context acme-prod -n staging cp ./config.yaml billing/web-0:/app/config.yaml",
    "kubectl --context acme-prod -n staging delete --raw=/api/v1/namespaces/billing",
    "kubectl --context acme-prod -n staging delete -- namespace billing",
    "kubectl --context acme-prod -n staging delete volumesnapshotcontents backup-1",
    "kubectl --context acme-prod -n staging delete deviceclasses gpu",
    "kubectl --context acme-prod -n staging delete deviceclasses/gpu",
    "kubectl --context acme-prod -n staging debug node/ip-10-0-0-1 --image=busybox",
    "kubectl --context acme-prod -n staging debug --image busybox node/worker-1 -- true",
    "kubectl --context acme-prod -n staging debug pod/web-0 node/worker-1 --image=busybox -- true",
    "kubectl --context acme-prod -n staging debug web-0 --image=busybox",
    "kubectl --context acme-prod -n staging proxy",
    "kubectl --context acme-prod -n staging apply -f staging.yaml --prune -l app=web",
    "kubectl --context acme-prod -n staging apply -f s.yaml --prune --prune-allowlist=core/v1/Namespace -l app=web",
    "kubectl --context acme-prod -n staging apply -k overlays/staging",
    "kubectl --context acme-prod -n staging delete roles.iam.aws.upbound.io payments-worker",
    "kubectl --context acme-prod -n staging rollout restart deployments.apps.example.io/web",
    "kubectl --context acme-prod -n staging delete pod web -f ns.yaml",
    "kubectl --context acme-prod -n staging delete pod/web",
    "kubectl --context acme-prod -n staging scale -f web.yaml --replicas 2",
    "kubectl --context acme-prod -n staging delete deploy web",
    "kubectl --context acme-prod -n staging create secret generic web --from-literal=a=b",
    "kubectl --context acme-prod -n staging label pods web app=web",
    "kubectl --context acme-prod -n staging patch deploy web -p '{}'",
    "kubectl --context acme-prod -n staging set image cronjob/web app=registry.io/web:2",
    "kubectl --context acme-prod -n staging exec web-1 -- true",
    "kubectl --context acme-prod -n staging cp ./config.yaml web-0:/app/config.yaml",
    "kubectl --context acme-prod -n staging rollout pause deployment/web",
    "helm --kube-context acme-prod --namespace staging uninstall web",
    "helm upgrade web ./chart --kube-context acme-prod",
    "helm upgrade web ./chart --kube-context acme-prod -n shop",
    "kubectl --context acme-prod -n staging delete pod $(echo web-0 -n app)",
    "kubectl --context acme-prod -n staging delete pod $(echo web-0 --namespace=app)",
    "kubectl --context acme-prod -n staging rollout restart deploy $NAMES",
    "kubectl --context acme-prod -n staging delete pod $PODS",
    "kubectl --context acme-prod -n staging set image deploy/web app=registry.io/web:${TAG}",
    "helm --kube-context acme-prod -n staging upgrade web ./chart $EXTRA",
    "sh -c \"kubectl --context acme-prod -n staging delete pod \\$0\" '-napp'",
]


@pytest.mark.parametrize("command", WRITABLE)
def test_a_write_in_a_writable_namespace_named_literally_passes(command: str) -> None:
    assert find_rule_refusal(command, PROD) is None
    assert find_rule_refusal(command, Config(prod_kube_contexts=("acme-prod",))) is not None


@pytest.mark.parametrize("command", NOT_WRITABLE)
def test_a_write_without_a_literal_writable_namespace_or_on_a_cluster_wide_kind_is_refused(command: str) -> None:
    refusal = find_rule_refusal(command, PROD)

    assert refusal is not None and "production context" in refusal
    assert "matches staging, pr-*, with no word the shell" in refusal and "send aide the exact command" in refusal


def test_writable_namespaces_come_from_config() -> None:
    config = map_toml_to_config({"prod_kube_writable_namespaces": ["staging", "pr-*"]})

    assert config.prod_kube_writable_namespaces == ("staging", "pr-*")
    assert "Writes pass" not in str(find_rule_refusal(NOT_WRITABLE[0], Config(prod_kube_contexts=("acme-prod",))))


DEPLOY = "helm upgrade web ./chart --kube-context acme-prod -n shop"


def _post(conn: sqlite3.Connection, command: str = DEPLOY) -> int:
    with transaction(conn):
        return add_post(
            conn, Party("conv-aide", "aide"), "decision", "Deploy web?", "", [], list(COMMAND_OPTIONS), 1000,
            command=command,
        )  # fmt: skip


def _decide(conn: sqlite3.Connection, command: str, session: str = "conv-aide") -> str:
    payload: dict[str, object] = {
        "session_id": session,
        "cwd": "/w",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    output = handle_pre_tool_use(conn, payload, PROD)
    return json.loads(output)["hookSpecificOutput"]["permissionDecision"] if output else "allow"


def _read_refusal(conn: sqlite3.Connection, command: str) -> str:
    payload: dict[str, object] = {
        "session_id": "conv-aide",
        "cwd": "/w",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    return json.loads(handle_pre_tool_use(conn, payload, PROD))["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    now = [10_000]
    monkeypatch.setattr("bridge.hooks.now_ms", lambda: now[0])
    return now


def test_an_approved_command_runs_once_only_in_the_posting_session_and_only_with_its_exact_text(
    tmp_path: Path, clock: list[int]
) -> None:
    conn = connect(tmp_path / "b.db")
    item = _post(conn, "helm  upgrade web ./chart\n --kube-context acme-prod -n shop")
    assert _decide(conn, DEPLOY) == "deny", "unanswered: no waiver"
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])

    assert _decide(conn, DEPLOY, session="conv-b") == "deny", "another session's exact match"
    assert _decide(conn, DEPLOY + " --wait") == "deny"
    assert _decide(conn, DEPLOY.replace("shop", "billing")) == "deny"
    assert _decide(conn, "  " + DEPLOY.replace(" -n", "   -n")) == "allow"
    assert _decide(conn, DEPLOY) == "deny", "a second run"


def test_a_session_that_did_not_ask_is_told_whose_the_approval_is_and_until_when(
    tmp_path: Path, clock: list[int]
) -> None:
    """The assistant carded a lead's command and ran it itself twice: the refusal only repeated the general rule."""
    conn = connect(tmp_path / "b.db")
    item = _post(conn)
    conn.execute("UPDATE user_items SET command_conversation = 'conv-lead' WHERE id = ?", (item,))
    conn.execute("INSERT INTO surfaces (surface, handle, updated_at) VALUES ('PANE-L', 'lead', 1)")
    conn.execute(
        "INSERT INTO instances (instance_id, pid, proc_start_ms, surface, conversation_id, first_seen_at, "
        "last_observed_at) VALUES ('1@1', 1, 1, 'PANE-L', 'conv-lead', 1, 1)"
    )
    assert "approved this command" not in _read_refusal(conn, DEPLOY), "not answered yet"
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])

    told = _read_refusal(conn, DEPLOY)
    assert "only for the session that asked for it: lead." in told
    assert map_ms_to_local_time(clock[0] + WAIVER_MS, "%H:%M:%S") in told
    assert "approved this command" not in _read_refusal(conn, DEPLOY + " --wait")
    assert _decide(conn, DEPLOY, session="conv-lead") == "allow", "the refused try left the approval"
    assert "approved this command" not in _read_refusal(conn, DEPLOY), "it is used up"


def test_an_approved_command_another_rule_refuses_is_told_that_rule_and_cannot_be_carded(
    tmp_path: Path, clock: list[int], bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    """An approved card chained three kubectl writes: the hook kept answering with the production rule, which the
    approval had lifted, and hid the chained-apply rule that still held."""
    chained = (
        "kubectl --context acme-prod -n shop apply -f a.yaml && kubectl --context acme-prod -n shop apply -f b.yaml"
    )
    conn = connect(tmp_path / "b.db")
    item = _post(conn, chained)
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])
    payload: dict[str, object] = {"session_id": "conv-aide", "cwd": "/w", "tool_name": "Bash",
                                  "tool_input": {"command": chained}}  # fmt: skip
    told = json.loads(handle_pre_tool_use(conn, payload, PROD))["hookSpecificOutput"]["permissionDecisionReason"]

    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    carded = bridge_env.cli("post", "decision", "Apply both?", "--body", "v2", "--command", chained, pid=team.a)

    assert "runs alone, not chained" in told and "production context" not in told
    assert carded.returncode == 2 and "no approval could run this command" in carded.stderr


def test_an_expired_waiver_is_refused(tmp_path: Path, clock: list[int]) -> None:
    conn = connect(tmp_path / "b.db")
    item = _post(conn)
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])
    clock[0] += WAIVER_MS + 1

    assert _decide(conn, DEPLOY) == "deny"


@pytest.mark.parametrize("answer", ["Don't run", "run it, but tomorrow"])
def test_another_answer_arms_nothing(tmp_path: Path, clock: list[int], answer: str) -> None:
    conn = connect(tmp_path / "b.db")
    item = _post(conn)
    with transaction(conn):
        reply_on_card(conn, item, answer, "sam", clock[0])

    assert _decide(conn, DEPLOY) == "deny"


def test_an_answer_the_assistant_relays_arms_nothing(tmp_path: Path, clock: list[int]) -> None:
    conn = connect(tmp_path / "b.db")
    item = _post(conn)
    with transaction(conn):
        answer_post(conn, item, "Run it", "sam", clock[0], relayed_by=Party("conv-aide", "aide"))

    assert _decide(conn, DEPLOY) == "deny"


@pytest.mark.parametrize("prod_writes", [None, "ask", "never"])
def test_prod_writes_never_offers_no_card_and_honours_no_approved_waiver(
    tmp_path: Path, clock: list[int], prod_writes: str | None
) -> None:
    config = replace(PROD, autonomy=MappingProxyType({"prod_writes": prod_writes} if prod_writes else {}))
    conn = connect(tmp_path / "b.db")
    item = _post(conn)
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])
    payload: dict[str, object] = {"session_id": "conv-aide", "cwd": "/w", "tool_name": "Bash"}

    output = json.loads(handle_pre_tool_use(conn, {**payload, "tool_input": {"command": DEPLOY}}, config) or "{}")
    reason = str(find_rule_refusal(DEPLOY, config))

    assert reason.startswith("bridge: acme-prod is a production context, and helm upgrade there is refused")
    if prod_writes == "never":
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "Sam runs anything else there themselves: no card can approve it." in reason
        assert "card:" not in reason and "15 minutes" not in reason
        assert conn.execute("SELECT command_run_at FROM user_items WHERE id = ?", (item,)).fetchone()[0] is None
    else:
        assert output == {}, "the approved waiver lets it run once"
        assert "send aide the exact command for a card: once sam approves the card" in reason
    assert find_rule_refusal("kubectl --context acme-prod get pods", config) is None


def test_a_waiver_lifts_only_the_production_rule(tmp_path: Path, clock: list[int]) -> None:
    conn = connect(tmp_path / "b.db")
    chained = "kubectl --context acme-prod -n shop apply -f web.yaml && echo done"
    item = _post(conn, chained)
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])

    assert _decide(conn, chained) == "deny"
    assert conn.execute("SELECT command_run_at FROM user_items WHERE id = ?", (item,)).fetchone()[0] is None


@pytest.mark.parametrize(("kind", "options"), [("done", []), ("decision", []), ("decision", ["Wait", "Run it"])])
def test_a_command_needs_a_question_with_an_approving_first_option(
    tmp_path: Path, kind: str, options: list[str]
) -> None:
    conn = connect(tmp_path / "b.db")

    with pytest.raises(MessageStateError, match="with the options Run it and Don't run"), transaction(conn):
        add_post(conn, Party("conv-aide", "aide"), kind, "Deploy?", "", [], options, 1000, command=DEPLOY)


def test_a_waiver_is_spent_only_when_no_other_check_refuses_the_command(tmp_path: Path, clock: list[int]) -> None:
    conn = connect(tmp_path / "b.db")
    unnamed = "kubectl --context acme-prod -n shop delete pod web && kubectl get pods"
    item = _post(conn, unnamed)
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])

    decision = handle_pre_tool_use(
        conn, {"session_id": "conv-aide", "cwd": "/w", "tool_name": "Bash", "tool_input": {"command": unnamed}}, PROD
    )

    assert "names no cluster" in json.loads(decision)["hookSpecificOutput"]["permissionDecisionReason"]
    assert conn.execute("SELECT command_run_at FROM user_items WHERE id = ?", (item,)).fetchone()[0] is None


@pytest.mark.parametrize(
    ("command", "denied"),
    [("kubectl --context acme-prod -n shop delete pod web", True), ("pytest -n 4", True), ("ls", False)],
)
def test_a_refusal_read_from_the_command_alone_holds_when_the_database_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str, denied: bool
) -> None:
    monkeypatch.setattr(hooks, "ON_MAC", True)
    # The suite's own local run sets this to let its tests run, which would lift the refusal under test.
    monkeypatch.delenv(hooks.SUITE_ON_MAC_ENV, raising=False)
    monkeypatch.setattr(hooks, "load_config", lambda: replace(PROD, worker_host="pod"))
    monkeypatch.setattr(hooks, "connect", Mock(side_effect=sqlite3.OperationalError("database is locked")))
    payload = {"session_id": "conv-aide", "cwd": "/w", "tool_name": "Bash", "tool_input": {"command": command}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    assert hooks.run_hook("PreToolUse") == 0

    out = capsys.readouterr().out
    assert (json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else None) == (
        "deny" if denied else None
    )


CARD_ANSWERS = [
    "curl -X POST -H 'X-Bridge: 1' http://127.0.0.1:8765/api/items/12/answer -d '{\"answer\":\"Run it\"}'",
    'curl -s -XPOST localhost:8765/api/items/$ID/reply -H X-Bridge:1 -d \'{"text":"go"}\'',
    "sqlite3 ~/.local/state/bridge/bridge.db \"UPDATE user_items SET answer='Run it', answered_at=1 WHERE id=12\"",
    'sqlite3 "$DB" \'insert or replace into user_items (id, answer) values (12, "Run it")\'',
    "echo 'DELETE FROM user_items WHERE id = 3' | sqlite3 ~/.local/state/bridge/bridge.db",
    "cd ~/.local/state/bridge && sqlite3 bridge.db 'UPDATE user_items SET answer=1'",
    'sqlite3 "$GUILD_HOME/state/bridge.db" "UPDATE user_items SET answer=1"',
    "sqlite3 ~/.guild-demo/state/bridge.db 'UPDATE user_items SET answer=1'",
    "wget -qO- --post-data='{}' http://127.0.0.1:8765/api/items/12/answer",
    "http POST :8765/api/items/12/reply text=go",
    "bash -c \"curl -X POST localhost:8765/api/items/12/answer -d '{}'\"",
    "ssh box curl -X POST localhost:8765/api/items/12/answer",
    "python3 -c \"import urllib.request as u; u.urlopen('http://h/api/items/12/answer', b'{}')\"",
    "node -e \"fetch('http://h/api/items/12/reply', {method: 'POST'})\"",
]
NOT_CARD_ANSWERS = [
    "sqlite3 ~/.local/state/bridge/bridge.db 'SELECT answer FROM user_items WHERE id = 12'",
    "curl -s http://127.0.0.1:8765/api/state",
    'sqlite3 $S/serve/state/bridge.db "UPDATE user_items SET resolved_at=NULL"',
    "python3 - <<'EOF'\nimport sqlite3\nold = 'UPDATE user_items SET answer=1'\nEOF",
    "grep -n api/items src/bridge/serve.py",
    "echo 'the owner POSTs /api/items/12/answer on the dashboard'",
    "cat > brief.md <<'EOF'\nDo not curl /api/items/12/answer; use the dashboard.\nEOF",
    "guild ask done 7 --claim 'refused: POST /api/items/12/reply is the owner only'",
    "git commit -m 'refuse curl to /api/items/1/answer'",
]


@pytest.mark.parametrize("command", CARD_ANSWERS)
def test_a_shell_command_that_answers_a_card_is_refused(tmp_path: Path, command: str) -> None:
    conn = connect(tmp_path / "b.db")
    payload: dict[str, object] = {
        "session_id": "c",
        "cwd": "/w",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }

    decision = json.loads(handle_pre_tool_use(conn, payload, PROD))["hookSpecificOutput"]

    assert decision["permissionDecision"] == "deny"
    assert decision["permissionDecisionReason"] == "bridge: only the owner answers their cards, on the dashboard."
    assert may_need_guard(list_guard_globs(), command), "the host's gate must start the guard for it"
    hook = tmp_path / "hook"
    hook.write_text("#!/bin/sh\ncat > /dev/null; echo started\n")
    hook.chmod(0o755)
    done = subprocess.run(
        ["sh", "-c", convert_event_to_command(str(hook), "PreToolUse")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={"BRIDGE_STATE_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert done.stdout.strip() == "started", "the Mac's gate must start the guard with no claim"


@pytest.mark.parametrize("command", NOT_CARD_ANSWERS)
def test_reading_cards_or_naming_the_routes_passes(tmp_path: Path, command: str) -> None:
    conn = connect(tmp_path / "b.db")

    assert _decide(conn, command) == "allow"


EXEC = "kubectl --context acme-prod exec web-0 -- env"
WRAPPED_EXECS = [
    "kubectl --context acme-prod get pods -o name | xargs -I{} kubectl --context acme-prod exec {} -- env",
    f"xargs -n1 {EXEC}",
    f"find . -name pods -exec {EXEC} \\;",
    f"watch -n 5 {EXEC}",
    f"parallel -j2 {EXEC} ::: a b",
    f"eval {EXEC}",
    f"stdbuf -oL {EXEC}",
    f"script -q /dev/null {EXEC}",
    f"script -q -c '{EXEC}' /dev/null",
    f"gtimeout 5 {EXEC}",
    f"caffeinate -i {EXEC}",
]


@pytest.mark.parametrize("command", [*WRAPPED_EXECS, "xargs kubectl exec web-0 -- env"])
def test_a_wrapped_production_write_or_unnamed_context_is_refused(tmp_path: Path, command: str) -> None:
    assert _decide(connect(tmp_path / "b.db"), command) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "kubectl --context acme-prod get pods -o name | xargs kubectl --context acme-prod get",
        "xargs kubectl --context dev exec web-0 -- env",
    ],
)
def test_a_wrapped_read_or_non_production_write_passes(tmp_path: Path, command: str) -> None:
    assert _decide(connect(tmp_path / "b.db"), command) == "allow"


def test_a_card_command_naming_a_context_the_kubeconfig_lacks_is_refused(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    """Two production cards failed when approved: they named a cluster the posting machine had no context for."""
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    assert bridge_env.cli("handle", "aide", pid=team.b).returncode == 0
    wrong = "kubectl --context cluster/acme-prod -n shop rollout restart deploy/web"
    right = wrong.replace("cluster/", "")
    refused = bridge_env.cli("post", "decision", "Restart web?", "--body", "v2", "--command", wrong, pid=team.a)
    known = bridge_env.cli("post", "decision", "Restart web?", "--body", "v2", "--command", right, pid=team.a)

    assert refused.returncode == 2 and "cluster/acme-prod" in refused.stderr
    assert "kubeconfig lacks" in refused.stderr
    assert known.returncode == 0, known.stderr


def test_a_command_drafted_by_a_lead_and_carded_by_the_assistant_runs_only_in_the_leads_session(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, clock: list[int]
) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    assert bridge_env.cli("handle", "aide", pid=team.b).returncode == 0
    drafted = bridge_env.cli("post", "decision", "Deploy web?", "--body", "v2", "--command", DEPLOY, pid=team.a)
    assert "sent to aide as draft message" in drafted.stdout, drafted.stderr
    carded = bridge_env.cli("post", "decision", "Deploy web for a?", "--command", f" {DEPLOY} ", pid=team.b)
    assert "is in the user's feed" in carded.stdout, carded.stderr
    conn = bridge_env.connect()
    with transaction(conn):
        reply_on_card(conn, 1, "Run it", "sam", clock[0])

    assert _decide(conn, DEPLOY, session="conv-b") == "deny", "the assistant only carded it"
    assert _decide(conn, DEPLOY, session="conv-a") == "allow"


def test_a_workers_command_is_traced_through_its_lead_to_the_worker(tmp_path: Path, clock: list[int]) -> None:
    conn = connect(tmp_path / "b.db")
    hops = [
        ("conv-w", "w", "conv-lead", "lead", WORKER_REPORT),
        ("conv-lead", "lead", "conv-aide", "aide", TO_ASSISTANT),
    ]
    with transaction(conn):
        for sender, handle, to, to_handle, post_type in hops:
            recipient = Recipient(to_handle, to, 1, "idle", None, False)
            body = f"Draft decision post, not shown to the owner: Deploy web?\nAnswer 1: Run it\nCommand: {DEPLOY}"
            sent = send_message(conn, Party(sender, handle), [recipient], "info", body, 1000)
            conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (post_type, sent.message_id))
    item = _post(conn)
    with transaction(conn):
        reply_on_card(conn, item, "Run it", "sam", clock[0])

    assert _decide(conn, DEPLOY, session="conv-aide") == "deny"
    assert _decide(conn, DEPLOY, session="conv-lead") == "deny"
    assert _decide(conn, DEPLOY, session="conv-w") == "allow"
