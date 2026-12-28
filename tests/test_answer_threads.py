import json
import re
import shutil
import sqlite3
from collections.abc import Generator
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import cast

import pytest
from conftest import BridgeEnv, SpawnProcess, http_request
from test_doc_style import run_node
from test_feed import start
from test_page_input_errors import DOM
from test_reviews import add_session

from bridge.board import USER_CONVERSATION, Party, add_ack, convert_user_message_to_parts, send_message
from bridge.config import Config
from bridge.db import MIGRATIONS, connect
from bridge.feed import (
    add_post,
    add_reply_to_answer_card,
    answer_post,
    post_from_user_to_room,
    reply_on_answer,
    reply_on_card,
    resolve_tab,
)
from bridge.guildview import map_db_to_guild
from bridge.leads import is_conversation_locked

PAGE = Path(__file__).parent.parent / "src/bridge/web/guild.html"
AIDE = Party("conv-aide", "aide")
ALEX = Party("conv-alex", "alex")
OWNER = "owner"


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection]:
    c = connect(tmp_path / "bridge.db")
    add_session(c, AIDE.conversation_id, AIDE.handle)
    add_session(c, ALEX.conversation_id, ALEX.handle)
    yield c
    c.close()


def reply(conn: sqlite3.Connection, sender: Party, parent_id: int, text: str, at_ms: int) -> int:
    """What `bridge reply` does in one transaction."""
    parent = conn.execute("SELECT from_conversation, from_handle FROM messages WHERE id = ?", (parent_id,)).fetchone()
    to = resolve_tab(conn, str(parent["from_conversation"]), str(parent["from_handle"]))
    sent = send_message(conn, sender, [to], "reply", text, at_ms, reply_to=parent_id)
    add_reply_to_answer_card(conn, sent.message_id, at_ms)
    return sent.message_id


def page(conn: sqlite3.Connection, now: int = 10**6) -> dict[str, object]:
    return map_db_to_guild(conn, Config(), now, lambda ref: "")


def answer_cards(conn: sqlite3.Connection) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], page(conn)["answers"])


def thread_of(card: dict[str, object]) -> list[tuple[object, object]]:
    return [(line["who"], line["body"]) for line in cast(list[dict[str, object]], card["thread"])]


def test_a_reply_to_the_owners_answer_on_a_question_card_makes_no_card(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "decision", "Ship v2?", "", [], ["Ship", "Wait"], 1000)
    answered = answer_post(conn, item, "Ship", OWNER, 2000)

    reply(conn, AIDE, answered.message_id, "Relayed.", 3000)

    assert answer_cards(conn) == []


def test_a_reply_to_a_question_on_a_card_makes_a_card_titled_with_the_owners_words(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "decision", 'Ship "v2" now?', "", [], ["Ship", "Wait"], 1000)
    asked, _ = reply_on_card(conn, item, "What does v2 change?", OWNER, 2000, ask=True)

    reply(conn, AIDE, asked.message_id, "Only the export page.", 3000)

    [card] = answer_cards(conn)
    assert (card["text"], card["body"], card["kind"], card["from"]) == (
        "What does v2 change?", f'On your decision Q#{item} "Ship "v2" now?"', "answer", "aide",
    )  # fmt: skip
    assert thread_of(card) == [(OWNER, "What does v2 change?"), ("aide", "Only the export page.")]
    [chat] = [p for p in cast(list[dict[str, object]], page(conn)["room"]) if p.get("id") == asked.message_id]
    assert [r["body"] for r in cast(list[dict[str, object]], chat["replies"])] == ["Only the export page."]


def test_a_second_reply_joins_the_card_marks_it_new_and_brings_back_an_okd_card(conn: sqlite3.Connection) -> None:
    room, _ = post_from_user_to_room(conn, Config(), OWNER, "Why is the nightly export slow?", 1000, None)
    first = reply(conn, AIDE, room.message_id, "It reads every row.", 2000)
    [card] = answer_cards(conn)
    conn.execute("UPDATE user_items SET opened_at = 2500, resolved_at = 2600 WHERE id = ?", (card["id"],))
    assert answer_cards(conn) == []

    reply(conn, ALEX, first, "An index fixes it; I can add one.", 3000)

    [again] = answer_cards(conn)
    assert (again["id"], again["unread"], again["from"]) == (card["id"], True, "aide")
    assert [who for who, _ in thread_of(again)] == [OWNER, "aide", "alex"]


def test_a_reply_on_an_answers_card_joins_it_and_the_follow_up_goes_to_the_last_writer(
    conn: sqlite3.Connection,
) -> None:
    item = add_post(conn, AIDE, "done", "Export fixed", "", [], [], 1000)
    question = reply_on_answer(conn, item, "Is the weekly one fixed too?", OWNER, "aide", 2000)
    assert [r.handle for r in question.recipients] == ["aide"]

    answer = reply(conn, ALEX, question.message_id, "Not yet; tomorrow.", 3000)
    follow_up = reply_on_answer(conn, item, "Tell me when it is.", OWNER, "aide", 4000)

    assert [r.handle for r in follow_up.recipients] == ["alex"]
    reply_to = conn.execute("SELECT reply_to FROM messages WHERE id = ?", (follow_up.message_id,)).fetchone()[0]
    assert reply_to == answer
    [card] = answer_cards(conn)
    assert card["id"] == item and [who for who, _ in thread_of(card)] == [OWNER, "alex", OWNER]


def test_a_follow_up_goes_to_the_assistant_when_the_last_writers_tab_is_locked(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "done", "Export fixed", "", [], [], 1000)
    question = reply_on_answer(conn, item, "Is the weekly one fixed too?", OWNER, "aide", 2000)
    reply(conn, ALEX, question.message_id, "Not yet; tomorrow.", 3000)
    conn.execute("UPDATE surfaces SET tab_name = '🔒 private' WHERE handle = 'alex'")
    is_locked = partial(is_conversation_locked, conn, Config())

    follow_up = reply_on_answer(conn, item, "Tell me when it is.", OWNER, "aide", 4000, is_locked)

    assert [r.handle for r in follow_up.recipients] == ["aide"]


def test_a_follow_up_goes_to_the_assistant_once_the_last_writers_tab_is_closed(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "done", "Export fixed", "", [], [], 1000)
    question = reply_on_answer(conn, item, "Is the weekly one fixed too?", OWNER, "aide", 2000)
    answer = reply(conn, ALEX, question.message_id, "Not yet; tomorrow.", 3000)
    conn.execute("UPDATE instances SET ended_at = 3500 WHERE conversation_id = ?", (ALEX.conversation_id,))

    follow_up = reply_on_answer(conn, item, "Who takes it over?", OWNER, "aide", 4000)

    assert [r.handle for r in follow_up.recipients] == ["aide"]
    reply_to = conn.execute("SELECT reply_to FROM messages WHERE id = ?", (follow_up.message_id,)).fetchone()[0]
    assert reply_to == answer, "it stays in the card's thread"


def test_an_answer_to_a_reply_sent_before_cards_kept_threads_joins_that_card(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "done", "Export fixed", "", [], [], 1000)
    aide = resolve_tab(conn, AIDE.conversation_id, AIDE.handle)
    body = f'Reply on aide\'s done post A#{item} "Export fixed": Is the weekly one fixed too?'
    earlier = send_message(conn, Party(USER_CONVERSATION, OWNER), [aide], "info", body, 2000)
    conn.execute("UPDATE messages SET board = 1 WHERE id = ?", (earlier.message_id,))

    reply(conn, AIDE, earlier.message_id, "Yes, both.", 3000)

    [card] = answer_cards(conn)
    assert card["id"] == item and thread_of(card) == [(OWNER, "Is the weekly one fixed too?"), ("aide", "Yes, both.")]


def test_a_card_with_a_new_reply_moves_to_the_top(conn: sqlite3.Connection) -> None:
    room, _ = post_from_user_to_room(conn, Config(), OWNER, "Why is the export slow?", 1000, None)
    first = reply(conn, AIDE, room.message_id, "It reads every row.", 2000)
    add_post(conn, AIDE, "done", "Export fixed", "", [], [], 3000)
    assert [c["text"] for c in answer_cards(conn)] == ["Export fixed", "Why is the export slow?"]

    add_ack(conn, ALEX, "alex", room.message_id, "seen", 3500)
    assert answer_cards(conn)[0]["text"] == "Export fixed", "an ack does not move it"

    reply(conn, ALEX, first, "An index fixes it.", 4000)

    assert [c["text"] for c in answer_cards(conn)] == ["Why is the export slow?", "Export fixed"]


def test_the_cards_thread_leaves_out_acks_and_locked_tabs(conn: sqlite3.Connection) -> None:
    room, _ = post_from_user_to_room(conn, Config(), OWNER, "Who owns the export?", 1000, None)
    reply(conn, AIDE, room.message_id, "Alex does.", 2000)
    add_ack(conn, ALEX, "alex", room.message_id, "seen", 2500)
    reply(conn, ALEX, room.message_id, "Yes, me.", 3000)
    conn.execute("UPDATE surfaces SET tab_name = '🔒 private' WHERE handle = 'alex'")

    [card] = answer_cards(conn)

    assert thread_of(card) == [(OWNER, "Who owns the export?"), ("aide", "Alex does.")]


def test_a_database_from_before_threads_keeps_its_answers(tmp_path: Path) -> None:
    raw = sqlite3.connect(tmp_path / "old.db")
    for migration in MIGRATIONS[:-1]:
        raw.executescript(migration)
    raw.execute(f"PRAGMA user_version = {len(MIGRATIONS) - 1}")
    raw.execute(
        "INSERT INTO user_items (created_at, from_conversation, from_handle, severity, text, source, kind) "
        "VALUES (1000, 'conv-alex', 'alex', 'info', 'Export fixed', 'agent', 'done')"
    )
    raw.commit()
    raw.close()

    with closing(connect(tmp_path / "old.db")) as c:
        [card] = cast(list[dict[str, object]], map_db_to_guild(c, Config(), 2000, lambda ref: "")["answers"])
    assert (card["text"], card["thread"]) == ("Export fixed", [])


def test_bridge_reply_to_the_owners_team_chat_post_shows_on_the_page(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, dashboard: str
) -> None:
    pids = start(bridge_env, spawn_process, agterm_tabs=False)
    posted = json.loads(
        http_request(dashboard + "/api/room", post=True, data={"text": "@b is the export done?", "reply_to": None})
    )
    assert posted["ok"], posted
    with bridge_env.connect() as db:
        question = db.execute("SELECT max(id) FROM messages WHERE from_conversation = ?", (USER_CONVERSATION,))
        question_id = int(question.fetchone()[0])

    replied = bridge_env.cli("reply", str(question_id), "Done at noon.", pid=pids["b"])

    assert replied.returncode == 0, replied.stderr
    [card] = json.loads(http_request(dashboard + "/api/guild"))["answers"]
    assert card["text"] == "@b is the export done?"
    assert [line["body"] for line in card["thread"]] == ["@b is the export done?", "Done at noon."]


THREAD_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
state.now = 5000;
const thread = [1, 2, 3, 4, 5].map((n) => ({ id: n, at: n * 1000, who: n % 2 ? "owner" : "aide", body: "line " + n }));
const posted = { id: 9, ref: "A#9", at: 1000, kind: "answer", from: "aide", text: "Why?", body: "", links: [],
                 refs: [], unread: true, ask: null, can_reply: true, thread };
const card = renderAnswerCard(posted);
const box = find(card, (n) => n.className === "thread");
const lines = box.children.filter((n) => n.className === "msg");
eq(lines.map((n) => n.hidden).join(), "true,true,false,false,false");
const more = find(box, (n) => n.className === "more");
eq(more.textContent, "Show all 5");
more.onclick();
eq(lines.every((n) => !n.hidden), true);
eq(more.hidden, true);
const reopened = find(renderAnswerCard(posted), (n) => n.className === "thread");
eq(reopened.children.filter((n) => n.className === "msg" && !n.hidden).length, 5);
eq(find(renderAnswerCard({ ...posted, id: 10, thread: [] }), (n) => n.className === "thread"), undefined);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_an_answer_card_shows_the_last_three_lines_of_its_thread_until_show_all(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    run_node(tmp_path, DOM + script.group(1) + THREAD_CHECKS)


PASTED = '{\n    "organization": "org_x1",\n    "emailVerified": true\n}'


@pytest.mark.parametrize("title", ["Export fixed", 'Set "kind": "b" in the config'])
def test_a_pasted_reply_is_stored_and_shown_as_typed_whatever_the_title_holds(
    conn: sqlite3.Connection, title: str
) -> None:
    item = add_post(conn, AIDE, "done", title, "", [], [], 1000)

    sent = reply_on_answer(conn, item, PASTED + "\n", OWNER, "aide", 2000)

    [card] = answer_cards(conn)
    assert thread_of(card) == [(OWNER, PASTED)]
    body = str(conn.execute("SELECT body FROM messages WHERE id = ?", (sent.message_id,)).fetchone()[0])
    assert body.endswith(f'"{title}": {PASTED}')
    [part] = convert_user_message_to_parts(sent.message_id, OWNER, body)
    assert PASTED in part.text, "the assistant gets the line breaks"


def test_an_old_flattened_reply_shows_whole(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "done", "Export fixed", "", [], [], 1000)
    flattened = '{     "organization": "org_x1",     "emailVerified": true }'

    reply_on_answer(conn, item, flattened, OWNER, "aide", 2000)

    assert thread_of(answer_cards(conn)[0]) == [(OWNER, flattened)]


def test_the_first_lines_indent_is_kept_and_blank_lines_around_go(conn: sqlite3.Connection) -> None:
    item = add_post(conn, AIDE, "done", "Export fixed", "", [], [], 1000)

    reply_on_answer(conn, item, "\n  \n    indented\n\n", OWNER, "aide", 2000)

    assert thread_of(answer_cards(conn)[0]) == [(OWNER, "    indented")]


OWN_WORDS_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const words = "    <img src=x onerror=alert(1)>\\n  a_b_c **not bold** `x`\\n- no list";
const own = renderOwnWords(words);
eq(own.className, "md own");
eq(own.children.map((child) => child.text).join(""), words);
const box = replyBox(() => sent++);
let sent = 0;
const press = (more) => box.onkeydown({ key: "Enter", preventDefault() {}, ...more });
press({ shiftKey: true });
press({ keyCode: 229 });
eq(sent, 0);
press({});
eq(sent, 1);
eq(typedWords("\\n\\n    {\\n}  \\n"), "    {\\n}");
process.exit(0);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_owners_words_show_as_text_and_shift_enter_does_not_send(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    run_node(tmp_path, DOM + script.group(1) + OWN_WORDS_CHECKS)
