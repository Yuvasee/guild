import json
import re
import shutil
import sqlite3
from collections.abc import Generator
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import BridgeEnv, SpawnProcess, http_request
from test_answer_threads import reply
from test_answers import answers, page_post
from test_asks import EVIDENCE, HOW, LEAD, WORKER
from test_doc_style import run_node
from test_feed import start
from test_leads import Team
from test_page_input_errors import DOM
from test_reviews import add_session

from bridge.asks import add_ask, claim_ask_done, start_ask, verify_ask
from bridge.attention import Question, map_page_to_ranked_page, map_streams_to_ranking
from bridge.board import MessageStateError, Party
from bridge.config import Config
from bridge.db import connect
from bridge.feed import add_post, answer_post, reply_on_answer, resolve_corrected_answers, withdraw_post
from bridge.guildview import ANSWERS_MAX, map_db_to_guild

PAGE = Path(__file__).parent.parent / "src/bridge/web/guild.html"
ALEX = Party("conv-alex", "alex")


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection]:
    c = connect(tmp_path / "bridge.db")
    yield c
    c.close()


def page(conn: sqlite3.Connection, now: int = 10**6) -> dict[str, Any]:
    return map_db_to_guild(conn, Config(), now, lambda ref: "")


def post(conn: sqlite3.Connection, kind: str, title: str, at: int, **extra: Any) -> int:
    return add_post(conn, ALEX, kind, title, "", [], [], at, **extra)


def test_questions_are_now_or_decide_and_work_that_waits_comes_before_older_decisions(conn: sqlite3.Connection) -> None:
    post(conn, "decision", "Old decision", 1000)
    post(conn, "blocked", "Stuck on access", 2000)
    post(conn, "decision", "Prod is down", 3000, urgent=True)

    needs = page(conn)["needs"]

    assert [(n["text"], n["message_type"]) for n in needs] == [
        ("Prod is down", "now"),
        ("Stuck on access", "decide"),
        ("Old decision", "decide"),
    ]

    add_session(conn, ALEX.conversation_id, ALEX.handle)
    answer_post(conn, int(cast(int, needs[0]["id"])), "Roll back", "owner", 4000)
    delivering = [n for n in page(conn)["needs"] if n.get("delivering")]
    assert [(n["text"], n["message_type"]) for n in delivering] == [("Prod is down", "decide")], "answered: not Now"


def test_answers_put_an_unopened_correction_first_results_newest_first_and_fyi_last(conn: sqlite3.Connection) -> None:
    wrong = post(conn, "done", "Main batches calls in one place", 1000)
    post(conn, "insight", "Pushed abc1234", 2000, fyi=True)
    post(conn, "done", "Export fixed", 3000)
    fix = post(conn, "done", "Main batches calls in two places", 4000, corrects_id=wrong)
    post(conn, "done", "Newest result", 5000)

    shown = page(conn)["answers"]

    assert [(a["text"], a["message_type"]) for a in shown] == [
        ("Main batches calls in two places", "correction"),
        ("Newest result", "result"),
        ("Export fixed", "result"),
        ("Main batches calls in one place", "result"),
        ("Pushed abc1234", "fyi"),
    ]
    assert shown[0]["corrects"] == {"id": wrong, "refs": [f"A#{wrong}"], "title": "Main batches calls in one place"}
    assert shown[3]["corrected_by"] == f"A#{fix}"
    assert shown[1]["corrects"] is None and shown[1]["corrected_by"] is None

    conn.execute("UPDATE user_items SET opened_at = 1 WHERE id = ?", (fix,))
    assert [a["text"] for a in page(conn)["answers"]][:2] == ["Newest result", "Main batches calls in two places"]


def test_a_second_correction_names_the_chain(conn: sqlite3.Connection) -> None:
    first = post(conn, "done", "SaaS takes 30k at once", 1000)
    second = post(conn, "done", "SaaS takes 30k: load test", 2000, corrects_id=first)
    third = post(conn, "done", "Nothing shows 30k at once is safe", 3000, corrects_id=second)

    [card] = [a for a in page(conn)["answers"] if a["id"] == third]

    assert card["corrects"] == {
        "id": second,
        "refs": [f"A#{second}", f"A#{first}"],
        "title": "SaaS takes 30k: load test",
    }


def test_a_withdrawn_correction_leaves_the_answer_plain_and_a_locked_answer_lends_no_title(
    conn: sqlite3.Connection,
) -> None:
    add_session(conn, ALEX.conversation_id, ALEX.handle)
    aide = Party("conv-aide", "aide")
    add_session(conn, aide.conversation_id, aide.handle)
    wrong = post(conn, "done", "Export fixed", 1000)
    withdrawn = add_post(conn, aide, "done", "Export fixed: daily only", "", [], [], 2000, corrects_id=wrong)
    withdraw_post(conn, aide, withdrawn, 3000)
    assert [a["corrected_by"] for a in page(conn)["answers"]] == [None]

    fix = add_post(conn, aide, "done", "Export fixed: weekly too", "", [], [], 4000, corrects_id=wrong)
    conn.execute("UPDATE surfaces SET tab_name = '\U0001f512 private' WHERE handle = 'alex'")
    [card] = page(conn)["answers"]
    assert (card["id"], card["corrects"]) == (fix, {"id": wrong, "refs": [f"A#{wrong}"], "title": ""})

    conn.execute("UPDATE surfaces SET tab_name = 'alex' WHERE handle = 'alex'")
    conn.execute("UPDATE surfaces SET tab_name = '\U0001f512 private' WHERE handle = 'aide'")
    assert [(a["id"], a["corrected_by"]) for a in page(conn)["answers"]] == [(wrong, None)], (
        "a hidden fix strikes nothing"
    )


def test_an_answer_a_late_reply_brings_back_stays_marked_by_its_kept_correction(conn: sqlite3.Connection) -> None:
    add_session(conn, ALEX.conversation_id, ALEX.handle)
    wrong = post(conn, "done", "Weekly export fixed", 1000)
    question = reply_on_answer(conn, wrong, "Did you run it?", "owner", "alex", 2000)

    def press_ok(item_id: int, at: int) -> None:
        conn.execute("UPDATE user_items SET resolved_at = ? WHERE id = ?", (at, item_id))
        resolve_corrected_answers(conn, item_id, at)

    press_ok(wrong, 2500)
    fix = post(conn, "done", "Weekly export still fails", 3000, corrects_id=wrong)
    press_ok(fix, 3500)
    withdrawn = post(conn, "done", "Weekly export: one more file", 4000, corrects_id=wrong)
    doubt = reply_on_answer(conn, withdrawn, "Which file?", "owner", "alex", 4200)
    withdraw_post(conn, ALEX, withdrawn, 4500)
    assert page(conn)["answers"] == []

    reply(conn, ALEX, question.message_id, "Yes, it ran.", 7000)
    reply(conn, ALEX, doubt.message_id, "None; I was wrong.", 7100)

    shown = {a["id"]: (a["message_type"], a["corrects"], a["corrected_by"]) for a in page(conn)["answers"]}
    assert shown == {wrong: ("result", None, f"A#{fix}"), withdrawn: ("result", None, None)}, (
        "the OK'd correction still marks it; the withdrawn one, back for its reply, marks nothing"
    )

    late_fix = post(conn, "done", "Weekly export: no extra file", 8000, corrects_id=withdrawn)
    assert next(a for a in page(conn)["answers"] if a["id"] == late_fix)["corrects"]["refs"] == [f"A#{withdrawn}"]
    press_ok(late_fix, 8500)
    assert [a["id"] for a in page(conn)["answers"]] == [wrong], "OK down a chain stops at the withdrawn correction"


def test_an_opened_correction_stays_on_the_page_past_the_answers_cut(conn: sqlite3.Connection) -> None:
    add_session(conn, ALEX.conversation_id, ALEX.handle)
    wrong = post(conn, "done", "Export fixed", 1000)
    fix = post(conn, "done", "Export fixed: daily only", 2000, corrects_id=wrong)
    for n in range(ANSWERS_MAX):
        post(conn, "done", f"Result {n}", 3000 + n)
    conn.execute("UPDATE user_items SET opened_at = 9000 WHERE id = ?", (fix,))

    shown = page(conn)
    assert fix in [a["id"] for a in shown["answers"]]
    assert (len(shown["answers"]), shown["answers_more"]) == (ANSWERS_MAX + 1, 1)


def test_corrects_and_fyi_are_for_news_and_corrects_names_an_answer(conn: sqlite3.Connection) -> None:
    question = post(conn, "decision", "Ship?", 1000)
    result = post(conn, "done", "Shipped", 2000)

    for kind, extra, refusal in [
        ("done", {"corrects_id": 999}, "no answer A#999 to correct"),
        ("done", {"corrects_id": question}, f"no answer A#{question} to correct"),
        ("decision", {"fyi": True}, "for done and insight posts"),
        ("blocked", {"corrects_id": result}, "for done and insight posts"),
        ("done", {"corrects_id": result, "fyi": True}, "never FYI"),
    ]:
        with pytest.raises(MessageStateError, match=refusal):
            post(conn, kind, "x", 3000, **extra)


def test_a_result_shows_whether_its_ask_was_checked(conn: sqlite3.Connection) -> None:
    claimed = add_ask(conn, "alex", "aide", "Fix the export", "tab", [], 100)
    start_ask(conn, claimed.id, WORKER, 200)
    claim_ask_done(conn, claimed.id, WORKER, "Fixed the export in PR 12", 300)
    checked = add_ask(conn, "alex", "aide", "Render tables", "tab", [], 100)
    start_ask(conn, checked.id, WORKER, 200)
    claim_ask_done(conn, checked.id, WORKER, "Tables render, PR 13 deployed", 300)
    verify_ask(conn, checked.id, LEAD, EVIDENCE, HOW, 4000)
    post(conn, "done", "Export fixed", 1000, ask_id=claimed.id)
    post(conn, "done", "Tables render", 2000, ask_id=checked.id)

    tables, export = page(conn)["answers"]

    assert (export["ask"]["claimed_not_checked"], export["ask"]["checked_by"]) == (True, None)
    assert (tables["ask"]["claimed_not_checked"], tables["ask"]["checked_by"]) == (False, LEAD.handle)
    assert tables["ask"]["checked_at"] == 4000

    add_session(conn, LEAD.conversation_id, "lead-l")
    conn.execute("UPDATE surfaces SET tab_name = '\U0001f512 private' WHERE handle = 'lead-l'")
    tables, _ = page(conn)["answers"]
    assert (tables["ask"]["checked_by"], tables["ask"]["checked_at"]) == (None, None), "a locked verifier is not named"


def test_a_status_line_with_a_reply_thread_keeps_a_card(conn: sqlite3.Connection) -> None:
    add_session(conn, ALEX.conversation_id, ALEX.handle)
    status = post(conn, "insight", "Pushed abc1234", 1000, fyi=True)
    assert [a["message_type"] for a in page(conn)["answers"]] == ["fyi"]

    reply_on_answer(conn, status, "Did CI pass?", "owner", "alex", 2000)

    assert [a["message_type"] for a in page(conn)["answers"]] == ["result"]


def test_work_that_waits_ranks_first_among_plain_questions_and_a_down_lead_tops_the_page() -> None:
    questions = [Question(1, 100, False, "boris"), Question(2, 200, False, "boris", work_waits=True)]
    assert [item.key for item in map_streams_to_ranking(questions, [], [])] == ["question:2", "question:1"]

    needs = [
        {"type": "post", "id": 1, "at": 1, "from": "boris", "kind": "decision", "message_type": "decide"},
        {"type": "lead-down", "message_type": "now"},
        {"type": "post", "id": 2, "at": 2, "from": "boris", "kind": "blocked", "message_type": "decide"},
    ]
    ranked = cast(list[dict[str, object]], map_page_to_ranked_page({"needs": needs}, {"prs": []}, [])["needs"])
    assert [(n["type"], n.get("id")) for n in ranked] == [("lead-down", None), ("post", 2), ("post", 1)]


def test_one_ok_on_a_correction_takes_the_corrected_answers_off_too(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str
) -> None:
    pids = start(bridge_env, spawn_process, agterm_tabs=False)
    for args in [
        ("post", "done", "Calls batch in one place"),
        ("post", "done", "Calls batch in one place: checked", "--corrects", "A#1"),
        ("post", "done", "Unrelated result"),
        ("post", "done", "Calls batch in two places", "--corrects", "2"),
    ]:
        done = bridge_env.cli(*args, pid=pids["a"])
        assert done.returncode == 0, done.stderr
    unknown = bridge_env.cli("post", "done", "Fix", "--corrects", "A#99", pid=pids["a"])
    worded = bridge_env.cli("post", "insight", "Correction: two places, not one", pid=pids["a"])

    assert unknown.returncode == 2 and "no answer A#99 to correct" in unknown.stderr
    assert worded.returncode == 0 and "add --corrects A#N" in worded.stderr
    assert "(done, corrects A#2)" in bridge_env.cli("post", "done", "Again", "--corrects", "A#2", pid=pids["a"]).stdout
    assert page_post(dashboard, "/api/items/4/resolve") == {"ok": True}
    assert [a["text"] for a in answers(dashboard)] == [
        "Again",
        "Correction: two places, not one",
        "Unrelated result",
    ], "A#4 corrected A#2, which corrected A#1: one OK took all three off"


def test_a_draft_carries_corrects_and_fyi_to_the_assistant(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    team = Team(bridge_env, spawn_process)
    assert team.enroll().returncode == 0
    assert bridge_env.cli("handle", "aide", pid=team.b).returncode == 0
    assert bridge_env.cli("post", "done", "Export fixed", pid=team.b).returncode == 0

    fix = bridge_env.cli("post", "done", "Export fixed for weekly too", "--corrects", "A#1", pid=team.a)
    status = bridge_env.cli("post", "insight", "Pushed abc1234", "--fyi", pid=team.a)

    assert fix.returncode == 0 and status.returncode == 0, status.stderr
    with closing(bridge_env.connect()) as db:
        bodies = [str(r[0]) for r in db.execute("SELECT body FROM messages ORDER BY id")]
    assert bodies[0].startswith("Draft done post (corrects A#1), not shown to the owner: Export fixed for weekly too")
    assert bodies[1].startswith("Draft insight post (fyi), not shown to the owner: Pushed abc1234")


def test_the_dashboard_paints_in_the_saved_theme_and_light_with_none(bridge_env: BridgeEnv, dashboard: str) -> None:
    plain = http_request(dashboard + "/")
    assert 'data-bridge-added="theme"' not in plain
    head = plain[: plain.index("</head>")]
    assert head.index('<script id="theme-first">') < head.index('[data-theme="dark"]'), "applied before first paint"

    (bridge_env.state_dir / "theme").write_text("dark\n")
    themed = http_request(dashboard + "/")
    told = '<script data-bridge-added="theme">window.bridgeTheme="dark";</script><script id="theme-first">'
    assert told in themed[: themed.index("</head>")]


THEME_SCRIPT = re.search(r'<script id="theme-first">(.*?)</script>', PAGE.read_text(), re.S)
MAIN_SCRIPT = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)

THEME_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
let systemDark = false;
const listeners = [];
globalThis.matchMedia = () => ({ matches: systemDark, addEventListener: (event, f) => listeners.push(f) });
globalThis.window = globalThis;
const load = (bridgeTheme, stored, dark = false) => {
  systemDark = dark;
  window.bridgeTheme = bridgeTheme;
  globalThis.localStorage = { getItem: (key) => key === "bridge-theme" ? stored : null };
  globalThis.document = { documentElement: { dataset: {} } };
  (0, eval)(SCRIPT);
  return document.documentElement.dataset;
};
eq(load(undefined, null).theme, "light");
eq(load(undefined, "dark").theme, "dark");
eq(load("light", "dark").theme, "light");
eq(load(undefined, "blue").theme, "light");
const auto = load("auto", null, true);
eq(auto.theme + " " + auto.themeChoice, "dark auto");
systemDark = false;
listeners.at(-1)();
eq(auto.theme, "light");
"""

CHOOSE_PRELUDE = """
document.documentElement = { dataset: {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener: () => {} });
globalThis.window = globalThis;
"""

CHOOSE_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
eq(document.documentElement.dataset.theme, "light");
const sent = [];
const kept = [];
answer = async (path, options) => { sent.push(path + " " + options.method + " " + options.body); return {}; };
localStorage.setItem = (key, value) => kept.push(key + "=" + value);
chooseTheme("dark");
eq(document.documentElement.dataset.theme, "dark");
eq(sent.join(), "/theme POST dark");
eq(kept.join(), "bridge-theme=dark");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_theme_is_the_saved_choice_else_the_browsers_copy_else_light(tmp_path: Path) -> None:
    assert THEME_SCRIPT is not None
    run_node(tmp_path, f"const SCRIPT = {json.dumps(THEME_SCRIPT.group(1))};\n{THEME_CHECKS}")


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_choosing_a_theme_applies_it_and_keeps_it_for_every_page(tmp_path: Path) -> None:
    assert THEME_SCRIPT is not None and MAIN_SCRIPT is not None
    run_node(tmp_path, DOM + CHOOSE_PRELUDE + THEME_SCRIPT.group(1) + MAIN_SCRIPT.group(1) + CHOOSE_CHECKS)


CARD_CHECKS = """
process.env.TZ = "UTC";
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const at = Date.UTC(2026, 11, 3, 9, 30);
state.now = at;
Date.now = () => at;
const text = (node) =>
  node.text !== undefined ? node.text : node.textContent + (node.children || []).map(text).join("");
const chip = (card) => find(card, (n) => n.className && n.className.startsWith("type "));
const has = (card, cls) => find(card, (n) => n.className === cls);

const question = { type: "post", id: 7, text: "Ship v2?", card: null, sections: [], options: ["Ship"],
                   question_ref: "Q#7", from: "alex", kind: "decision", at, links: [], urgent: false };
const decide = renderNeedCard({ ...question, message_type: "decide" });
eq(decide.className, "card");
eq(chip(decide).className + " " + text(chip(decide)), "type decide ?Decide");
eq(has(decide, "work-waits"), undefined);
const blocked = renderNeedCard({ ...question, kind: "blocked", message_type: "decide" });
eq(text(has(blocked, "work-waits")), "work waits");
const now = renderNeedCard({ ...question, urgent: true, message_type: "now" });
eq(now.className + " / " + text(chip(now)), "card now / !Now");
const down = renderNeedCard({ type: "lead-down", lead: "Boris", surface: "s", text: "Boris is down",
                              message_type: "now" });
eq(down.className + " / " + chip(down).className, "card now / type now");
eq(chip(renderDeliveringCard({ ...question, message_type: "decide", answer: "yes", answer_to: "alex",
                               delivering: true })).className, "type decide");

const answer0 = { id: 4, ref: "A#4", at, kind: "done", from: "alex", text: "Calls batch in one place", body: "",
                  links: [], refs: [], unread: false, ask: null, can_reply: true, thread: [], corrects: null,
                  corrected_by: null, message_type: "result" };
const checkedAsk = { id: 617, words: "Render tables", claimed_not_checked: false, checked_by: "lead",
                     checked_at: Date.UTC(2026, 11, 3, 2, 15) };
const result = renderAnswerCard({ ...answer0, ask: checkedAsk });
eq(result.className + " / " + text(chip(result)), "card answer result / \\u2713Result");
eq(text(has(result, "checked")), "\\u2713 Checked by lead at 02:15");
const claimed = renderAnswerCard({ ...answer0, ask: { id: 625, words: "", claimed_not_checked: true, checked_by: null,
                                                        checked_at: null } });
eq(text(has(claimed, "unchecked")), "Claimed done, not checked yet");
eq(has(claimed, "checked"), undefined);

const correction = { ...answer0, id: 5, ref: "A#5", text: "Calls batch in two places", message_type: "correction",
                     corrects: { id: 4, refs: ["A#4", "A#1"], title: "Calls batch in one place" } };
state.answers = [correction, { ...answer0, corrected_by: "A#5" }];
const fixCard = renderAnswerCard(correction);
eq(fixCard.className + " / " + text(chip(fixCard)), "card answer correction / \\u21baCorrection");
const line = find(fixCard, (n) => n.className === "source");
eq(text(line), "Corrects A#4, which corrected A#1: \\u201cCalls batch in one place\\u201d");
eq(find(line, (n) => n.tag === "a").href, "#answer-4");
const old = renderAnswerCard({ ...answer0, corrected_by: "A#5" });
eq(old.className, "card answer result corrected");
eq(old.id, "answer-4");
eq(chip(old), undefined);
eq(text(find(old, (n) => n.className === "source")),
   "\\u21ba Corrected by A#5 \\u00b7 OK on the correction takes this off too");
state.answers = [{ ...answer0, corrected_by: "A#5" }];
eq(text(find(renderAnswerCard(state.answers[0]), (n) => n.className === "source")), "\\u21ba Corrected by A#5");
state.answers = [correction];
eq(find(renderAnswerCard(correction), (n) => n.tag === "a" && n.href === "#answer-4"), undefined);

const fyi = (id, title, minute) => ({ ...answer0, id, ref: "A#" + id, text: title, message_type: "fyi",
                                      at: Date.UTC(2026, 11, 3, 0, minute) });
const mergedNotice = { ...fyi(9, "merged the scan stage", 50), body: "Merged, not deployed: its lead was told.",
                       links: [{ label: "c0ffee1", url: "https://github.com/Org/app/commit/c0ffee1" }] };
Node.prototype.remove = function () {
  if (this.parent) this.parent.children = this.parent.children.filter((n) => n !== this);
};
Node.prototype.insertBefore = function (node, before) {
  node.remove();
  const at = this.children.indexOf(before);
  this.children.splice(at < 0 ? this.children.length : at, 0, node);
  node.parent = this;
};
state.answers = [correction, fyi(8, "pushed abc1234", 41), mergedNotice];
const box = new Node("div");
showSection = () => box;
renderAnswers();
eq(box.children.map((n) => n.className).join(), "card answer correction,fyi");
const row = box.children[1];
eq(row.tag + " " + row.className, "div fyi");
eq(find(row, (n) => n.tag === "details" || n.tag === "summary"), undefined);
const heading = find(row, (n) => n.className === "fyi-heading");
eq(text(heading).startsWith("\\u24d8FYI2 status linessince 00:41"), true);
const lines = find(row, (n) => n.tag === "ul").children;
eq(lines.map((li) => li.children[0].text).join(" | "), "pushed abc1234 | merged the scan stage");
eq(text(find(lines[1], (n) => n.className === "md")).includes("Merged, not deployed"), true);
eq(find(lines[1], (n) => n.tag === "a").href, "https://github.com/Org/app/commit/c0ffee1");

const shown = new Node("div");
showSection = () => shown;
state.answers_to_you = true;
const fyiFix = { ...correction, to_you: true, corrects: { id: 8, refs: ["A#8"], title: "pushed abc1234" } };
state.answers = [fyiFix, { ...fyi(8, "pushed abc1234", 41), corrected_by: "A#5" }, mergedNotice];
renderAnswers();
eq(shown.children.map((n) => n.className).join(), "answer-group-heading,card answer correction,other-posts");
eq(findAnswerGroupNodes().otherPosts.children.map((n) => n.className).join(), "answer-group-heading,card answer fyi corrected,fyi");
eq(findAnswerGroupNodes().otherPosts.tag, "div", "other posts are never folded");
eq(findAnswerGroupNodes().otherPosts.children[1].id, "answer-8");
const linkedCard = shown.children[1];
eq(find(linkedCard, (n) => n.tag === "a").href, "#answer-8");
state.answers = [fyiFix, mergedNotice];
renderAnswers();
eq(shown.children[1] === linkedCard, false);
eq(find(shown.children[1], (n) => n.tag === "a" && n.href === "#answer-8"), undefined);
state.answers_to_you = false;
renderAnswers();
eq(shown.children.map((n) => n.className).join(), "card answer correction,fyi");
eq(findAnswerGroupNodes().otherPosts.children.length, 1);
const resolved = [];
answer = async (path) => { resolved.push(path); return { json: async () => ({ ok: true }) }; };
(async () => {
  await find(heading, (n) => n.className === "ok").onclick();
  eq(resolved.join(), "/api/items/8/resolve,/api/items/9/resolve");
})().catch((error) => { console.error(error); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_every_card_carries_its_type_chip_and_fyi_folds_into_one_row(tmp_path: Path) -> None:
    assert MAIN_SCRIPT is not None
    run_node(tmp_path, DOM + MAIN_SCRIPT.group(1) + CARD_CHECKS)


ASSISTANT = Party("conv-aide", "aide")


def test_only_the_assistants_answers_to_an_ask_or_a_reply_of_the_owner_are_answers_to_you(
    conn: sqlite3.Connection,
) -> None:
    add_session(conn, ASSISTANT.conversation_id, ASSISTANT.handle)
    ask = add_ask(conn, "aide", "aide", "Why is triage empty?", "tab", [], 100, question=True)
    lead_ask = add_ask(conn, "alex", "aide", "Fix the export", "tab", [], 100)
    on_ask = add_post(conn, ASSISTANT, "done", "Triage is the team's inbox", "", [], [], 1000, ask_id=ask.id)
    replied_on = add_post(conn, ASSISTANT, "insight", "Backports merged", "", [], [], 2000, fyi=True)
    reply_on_answer(conn, replied_on, "Which release?", "owner", "aide", 2500)
    correction = add_post(conn, ASSISTANT, "done", "Triage: one more state", "", [], [], 3000, corrects_id=on_ask)
    no_ask = add_post(conn, ASSISTANT, "done", "Digest posted", "", [], [], 4000)
    lead_done = post(conn, "done", "Export fixed", 5000, ask_id=lead_ask.id)
    status_line = add_post(conn, ASSISTANT, "insight", "Pushed abc1234", "", [], [], 6000, fyi=True)
    add_session(conn, ALEX.conversation_id, ALEX.handle)
    asked_on_lead = post(conn, "done", "Retry cap added", 500)
    owner_reply = reply_on_answer(conn, asked_on_lead, "Which release?", "owner", "alex", 600)
    reply(conn, ASSISTANT, owner_reply.message_id, "Release 2", 700)

    to_you = {a["id"]: a["to_you"] for a in page(conn)["answers"]}
    split_on = map_db_to_guild(conn, Config(answers_to_you=True), 10**6, lambda ref: "")

    assert page(conn)["answers_to_you"] is False and split_on["answers_to_you"] is True

    assert to_you == {
        correction: True,
        replied_on: True,
        on_ask: True,
        asked_on_lead: True,
        lead_done: False,
        no_ask: False,
        status_line: False,
    }


def test_the_assistant_cannot_post_an_answer_without_the_owners_ask(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    pids = start(bridge_env, spawn_process, agterm_tabs=False)
    assert bridge_env.cli("handle", "aide", pid=pids["b"]).returncode == 0
    with bridge_env.connect() as db:
        db.execute(
            "INSERT INTO asks (owner, recorded_by, words, source, state, created_at, updated_at) "
            "VALUES ('aide', 'aide', 'Why is triage empty?', 'tab', 'open', 1, 1)"
        )
    assert bridge_env.cli("post", "done", "Digest posted", pid=pids["b"]).returncode == 0, "off, as anyone posts"
    assert bridge_env.cli("tell-user", "Digest posted", pid=pids["b"]).returncode == 0
    config = bridge_env.root / "config.toml"
    config.write_text(config.read_text() + "answers_to_you = true\n")
    with bridge_env.connect() as db:
        db.execute("UPDATE conversations SET owner_prompt_at = NULL")

    refused = bridge_env.cli("post", "done", "Triage explained", pid=pids["b"])
    old_form = bridge_env.cli("tell-user", "Triage explained", pid=pids["b"])

    assert refused.returncode == 2 and "pass --ask N of the owner's question" in refused.stderr
    assert old_form.returncode == 2 and "use bridge post insight" in old_form.stderr
    for args in [("--ask", "1"), ("--fyi",)]:
        done = bridge_env.cli("post", "done", "Triage explained", *args, pid=pids["b"])
        assert done.returncode == 0, done.stderr
    assert bridge_env.cli("post", "done", "Triage: one more state", "--corrects", "A#1", pid=pids["b"]).returncode == 0
    assert bridge_env.cli("post", "done", "Export fixed", pid=pids["a"]).returncode == 0, "a lead needs no ask"
    question = bridge_env.cli("tell-user", "Which release?", "--action", pid=pids["b"])
    assert question.returncode == 0, "a question is no answer: " + question.stderr

    with bridge_env.connect() as db:
        db.execute(
            "INSERT INTO asks (owner, recorded_by, words, source, state, created_at, updated_at, question) "
            "VALUES ('aide', 'aide', 'Does this override the settings?', 'tab', 'open', 1, 1, 1)"
        )
        db.execute("UPDATE conversations SET owner_prompt_at = 1")
    folded = bridge_env.cli("post", "insight", "No override", "--ask", "2", "--fyi", pid=pids["b"])
    status = bridge_env.cli("post", "insight", "No override", "--fyi", pid=pids["b"])
    assert folded.returncode == 2 and "drop --fyi" in folded.stderr, "an answer to the owner's question is not folded"
    assert status.returncode == 2 and "this turn answers" in status.stderr, (
        "nothing is folded in a turn the owner began"
    )


GROUP_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const textOf = (node) => node.children.map((part) => part.text ?? part.textContent).join("");
const answerOf = (id, to_you, unread, message_type = "result") => ({ id, to_you, unread, message_type });
state.answers = [answerOf(1, true, true), answerOf(2, true, false), answerOf(3, false, true),
                 answerOf(4, false, true, "fyi")];
const { toYou, other, statusLines } = groupAnswers(state.answers);
eq([toYou, other, statusLines].map((part) => part.map((a) => a.id).join()).join(" | "), "1,2 | 3 | 4");
renderAnswerGroupCounts();
eq(textOf(findAnswerGroupNodes().answersToYouHeading), "Answers to you2 posts · 1 unread");
eq(textOf(findAnswerGroupNodes().otherPostsHeading), "Other posts1 post · 1 unread");
state.answers = [answerOf(3, false, false)];
renderAnswerGroupCounts();
eq(textOf(findAnswerGroupNodes().answersToYouHeading), "Answers to younone waiting");
eq(textOf(findAnswerGroupNodes().otherPostsHeading), "Other posts1 post · none unread");
state.answers = [answerOf(5, true, true)];
const keptFromAnEarlierRefresh = { ...state.answers[0] };
openAnswer(keptFromAnEarlierRefresh, new Node("div"));
eq(textOf(findAnswerGroupNodes().answersToYouHeading), "Answers to you1 post · none unread");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_answers_split_into_answers_to_you_and_other_posts_each_with_its_unread_count(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    run_node(tmp_path, DOM + script.group(1) + GROUP_CHECKS)
