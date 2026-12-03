import json
import shutil
from pathlib import Path
from typing import cast

import pytest
from conftest import BridgeEnv, SpawnProcess, http_request
from test_doc_style import run_node
from test_message_types import MAIN_SCRIPT
from test_page_input_errors import DOM
from test_typing import Team, _overdue_message_to  # pyright: ignore[reportPrivateUsage]

from bridge.colleague_comments import release_failed_choice
from bridge.config import Config, Watcher
from bridge.feed import dismiss_need, take_new_undelivered_tabs, tell_of_undelivered_tab
from bridge.guildview import map_db_to_guild
from bridge.status_watchers import alert_watchers

AT = 1000 + 11 * 60_000
CONFIG = Config(assistant_handle="old-b")


def _undelivered_cards(bridge_env: BridgeEnv) -> list[dict[str, object]]:
    with bridge_env.connect() as conn:
        needs = map_db_to_guild(conn, CONFIG, AT, str)["needs"]
    return [n for n in cast(list[dict[str, object]], needs) if n["type"] == "undelivered"]


def _tell_assistant_tab(bridge_env: BridgeEnv, at: int) -> None:
    with bridge_env.connect() as conn:
        [tab] = take_new_undelivered_tabs(conn, CONFIG, at)
        tell_of_undelivered_tab(conn, CONFIG, tab, None, at)


def _deliver(bridge_env: BridgeEnv, message_id: int) -> None:
    with bridge_env.connect() as conn:
        conn.execute("UPDATE message_recipients SET offered_at = 5 WHERE message_id = ?", (message_id,))


@pytest.fixture
def team(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> Team:
    config_file = Path(bridge_env.env["BRIDGE_CONFIG"])
    config_file.write_text(config_file.read_text() + 'assistant_handle = "old-b"\n')
    return Team(bridge_env, spawn_process)


def test_the_assistants_card_goes_once_its_message_is_offered_without_waiting_for_maintenance(
    bridge_env: BridgeEnv, team: Team
) -> None:
    message_id = _overdue_message_to(bridge_env, "old-b", team.a, typed=False)
    _tell_assistant_tab(bridge_env, AT)
    before = _undelivered_cards(bridge_env)
    _deliver(bridge_env, message_id)

    assert len(before) == 1
    assert _undelivered_cards(bridge_env) == []


def test_later_overdue_mail_gets_its_own_notice_when_the_named_message_arrives(
    bridge_env: BridgeEnv, team: Team
) -> None:
    first = _overdue_message_to(bridge_env, "old-b", team.a, typed=False)
    second = _overdue_message_to(bridge_env, "old-b", team.a, typed=False)
    _tell_assistant_tab(bridge_env, AT)
    _deliver(bridge_env, first)
    _tell_assistant_tab(bridge_env, AT + 30_000)

    [card] = _undelivered_cards(bridge_env)
    assert f"has not received #{second} for" in str(card["text"])


def test_a_dismissed_notice_stays_off_and_a_later_messages_notice_shows(bridge_env: BridgeEnv, team: Team) -> None:
    first = _overdue_message_to(bridge_env, "old-b", team.a, typed=False)
    _tell_assistant_tab(bridge_env, AT)
    [card] = _undelivered_cards(bridge_env)
    with bridge_env.connect() as conn:
        dismiss_need(conn, str(card["dismiss_key"]), AT)
    dismissed = _undelivered_cards(bridge_env)
    _deliver(bridge_env, first)
    second = _overdue_message_to(bridge_env, "old-b", team.a, typed=False)
    _tell_assistant_tab(bridge_env, AT + 30_000)

    assert dismissed == []
    [later] = _undelivered_cards(bridge_env)
    assert f"#{second}" in str(later["text"])


def test_a_dismissed_watcher_card_comes_back_after_the_watcher_recovers(bridge_env: BridgeEnv, tmp_path: Path) -> None:
    status = tmp_path / "status.json"
    config = Config(watchers=(Watcher(str(status), "devbox"),))
    failed = {
        "status": "failed",
        "needs_owner": True,
        "summary": "login needed",
        "last_run_utc": "2026-11-04T11:58:00Z",
    }
    now = 1_793_793_600_000

    def cards() -> list[dict[str, object]]:
        with bridge_env.connect() as conn:
            needs = map_db_to_guild(conn, config, now, str)["needs"]
        return [n for n in cast(list[dict[str, object]], needs) if n["type"] == "watcher"]

    status.write_text(json.dumps(failed))
    [card] = cards()
    with bridge_env.connect() as conn:
        dismiss_need(conn, str(card["dismiss_key"]), now)
        alert_watchers(conn, config, now)
    still_failed = cards()
    status.write_text(json.dumps({**failed, "status": "ok"}))
    with bridge_env.connect() as conn:
        alert_watchers(conn, config, now)
    status.write_text(json.dumps(failed))

    assert still_failed == []
    assert len(cards()) == 1


def test_a_dismissed_lead_down_card_comes_back_at_the_leads_next_downtime(bridge_env: BridgeEnv, team: Team) -> None:
    team.enroll()

    def cards() -> list[dict[str, object]]:
        with bridge_env.connect() as conn:
            needs = map_db_to_guild(conn, CONFIG, AT, str)["needs"]
        return [n for n in cast(list[dict[str, object]], needs) if n["type"] == "lead-down" and n["lead"] == "Alex"]

    def end_session() -> None:
        with bridge_env.connect() as conn:
            conn.execute("UPDATE instances SET ended_at = 5, status = 'ended' WHERE conversation_id = 'conv-a'")

    end_session()
    [card] = cards()
    with bridge_env.connect() as conn:
        dismiss_need(conn, str(card["dismiss_key"]), AT)
    dismissed = cards()
    with bridge_env.connect() as conn:
        conn.execute(
            "INSERT INTO instances"
            " (instance_id, pid, proc_start_ms, surface, first_seen_at, last_observed_at, ended_at, status)"
            " SELECT 'next', pid, proc_start_ms + 1, surface, 6, 7, 8, 'ended' FROM instances"
            " WHERE conversation_id = 'conv-a'"
        )

    assert dismissed == []
    assert len(cards()) == 1


def test_a_failed_reply_forgets_that_its_posting_card_was_dismissed(bridge_env: BridgeEnv, team: Team) -> None:
    with bridge_env.connect() as conn:
        dismiss_need(conn, "colleague-posting:57", AT)
        dismiss_need(conn, "colleague-posting:571", AT)
        release_failed_choice(conn, 57, "GitHub refused it")
        left = [r[0] for r in conn.execute("SELECT key FROM dismissed_needs")]

    assert left == ["colleague-posting:571"]


def test_only_the_page_may_dismiss_a_card(bridge_env: BridgeEnv, dashboard: str) -> None:
    url = dashboard + "/api/needs/dismiss"
    key: dict[str, object] = {"key": "lead-down:alex:conv-a:1"}
    for headers in ({"Origin": "http://evil.example"}, {"X-Bridge": ""}, {"Sec-Fetch-Site": "cross-site"}):
        http_request(url, post=True, data=key, headers=headers, expect=403)
    with bridge_env.connect() as conn:
        refused = conn.execute("SELECT count(*) FROM dismissed_needs").fetchone()[0]
    http_request(url, post=True, data={"key": ""}, expect=400)
    http_request(url, post=True, data=key)
    with bridge_env.connect() as conn:
        stored = [r[0] for r in conn.execute("SELECT key FROM dismissed_needs")]

    assert refused == 0
    assert stored == [key["key"]]


BUTTON_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const posted = [];
fetch = async (path, options) => {
  if (options) posted.push([path, JSON.parse(options.body)]);
  return { status: 200, json: async () => ({ ok: true }) };
};
state.now = 1000;
const button = (card, label) => find(card, (n) => n.tag === "button" && n.textContent === label);
const post_ = { type: "post", id: 7, text: "Ship v2?", urgent: false, card: null, sections: [], options: [],
                question_ref: "Q#7", from: "alex", kind: "decision", at: 0, links: [] };
const colleague = { type: "post", id: 8, text: "t", question_ref: "Q#8", from: "alex", at: 0,
                    colleague: { status: "pending", draft: "d", note: "n", author: "a", label: "l", url: "u" } };
for (const [need, label] of [
  [post_, "Dismiss"],
  [{ ...post_, delivering: true, answer: "y", answer_to: "alex" }, "Dismiss"],
  [colleague, "I'll answer myself"],
]) if (!button(renderNeedCard(need), label)) throw new Error("no remove button: " + JSON.stringify(need));
(async () => {
  for (const need of [
    { type: "lead-down", text: "down", surface: "s" },
    { type: "undelivered", text: "not received", surface: "s" },
    { type: "watcher", text: "failed", path: "/w" },
    { ...colleague, colleague: { ...colleague.colleague, status: "posting" } },
  ]) {
    posted.length = 0;
    await button(renderNeedCard({ ...need, dismiss_key: "k:" + need.type }), "Dismiss").onclick();
    eq(JSON.stringify(posted[0]), JSON.stringify(["/api/needs/dismiss", { key: "k:" + need.type }]));
  }
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_every_kind_of_card_has_a_button_that_takes_it_off(tmp_path: Path) -> None:
    assert MAIN_SCRIPT is not None
    run_node(tmp_path, DOM + MAIN_SCRIPT.group(1) + BUTTON_CHECKS)
