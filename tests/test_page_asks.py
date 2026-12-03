import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_page_input_errors import DOM, PAGE

# The asks block's own nodes, so the checks can read what the page wrote and call the handlers it set.
ASK_NODES = """
Date.now = () => 1_000_000;
Node.prototype.addEventListener = function (type, handler) { (this.handlers ||= {})[type] = handler; };
Node.prototype.querySelector = function (selector) {
  return find(this, (n) => n.classList && n.classList.contains(selector.replace(/^\\w*\\./, "")));
};
const askNodes = {};
for (const id of ["asks-count", "asks-status", "ask-text", "ask-compose", "ask-recorded", "asks-list"]) {
  askNodes[id] = new Node(id === "ask-text" ? "textarea" : "div");
  askNodes[id].style = {};
}
const askBody = new Node("div");
askBody.insertBefore = (node, before) => {
  const at = before ? askBody.children.indexOf(before) : askBody.children.length;
  askBody.children.splice(at, 0, node);
  node.remove = () => askBody.children.splice(askBody.children.indexOf(node), 1);
};
const pageById = document.getElementById;
document.getElementById = (id) => askNodes[id] || pageById(id);
document.querySelector = (selector) => selector === "#asks-list > .body" ? askBody : stub();
"""

CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const settle = () => new Promise((resolve) => setImmediate(resolve));
const text = (node) => node.children.map((c) => c.text ?? c.textContent).join("");
(async () => {
  refreshing = true;
  state.now = 1_000_000;
  const ask = (id, words, state, more) => ({ id, owner: "alex", words, state, overdue: false, claim: null, by: null,
    verifier: null, at: 0, done_at: null, updated_at: 0, wait: null, ...more });
  state.asks = { verified: [], active: [
    ask(1, "Answer the vendor", "open", { overdue: true, summary: "Reply to the vendor about the contract" }),
    ask(2, "Grant the bot org rights", "in_progress", { wait: { on: "owner", why: "admin only", by: "alex", at: 0 },
      on_you: true, waits_for: [{ text: "your review of Web#12", url: "/reviews/Acme/Web/12/doc" },
        { text: "your answer to Q#7", url: "#q-7" }] }),
    ask(3, "Move the export button", "in_progress"),
    ask(4, "Show totals on the status page", "done_claimed", { claim: "Deployed it", by: "mira", done_at: 0 }),
  ] };
  renderAsks();
  eq(askNodes["asks-count"].textContent, "4 active");
  eq(text(askNodes["asks-status"]), "1 waiting on you · 1 to verify · 1 in progress · 1 open · 1 late");
  const heads = askBody.children.filter((n) => n.tag === "h3").map((n) => n.textContent);
  eq(heads.join(" | "), "▾ Waiting on you · 1 | ▾ To verify · 1 | ▾ In progress · 1 | ▾ Open · 1");
  const cards = askBody.children.filter((n) => n.tag === "div");
  eq(cards.map((c) => c.title).join(" | "),
    "Grant the bot org rights | Show totals on the status page | Move the export button | Answer the vendor");
  eq(cards[3].className, "ask late");
  eq(cards[3].querySelector(".meta").textContent, "#1 · alex · open · 16m old, updated 16m ago · late");
  eq(cards[1].querySelector(".meta").textContent, "#4 · alex · claimed done by mira 16m ago, no verifier yet");
  eq(text(cards[3].querySelector(".words")), "Reply to the vendor about the contract");
  eq(text(cards[2].querySelector(".words")), "No summary yet: Move the export button");
  const waits = cards[0].querySelector(".waits");
  eq(text(waits), "Waits for your review of Web#12, your answer to Q#7");
  eq(waits.children.filter((n) => n.tag === "a").map((n) => n.href + " " + (n.target || "")).join(" | "),
    "/reviews/Acme/Web/12/doc _blank | #q-7 ");
  eq(cards[2].querySelector(".waits"), undefined);
  state.asks = { verified: [], active: [
    ask(5, "Rename the bucket", "open",
      { on_you: true, wait: { on: "owner", why: "Theo picks the name", by: "alex", at: 0 } }),
    ask(6, "Rotate the key", "open", { on_you: true, wait: { on: "owner", why: "", by: "alex", at: 0 } }),
  ] };
  renderAsks();
  const [said, unknown] = askBody.children.filter((n) => n.tag === "div").map((c) => c.querySelector(".waits"));
  eq(text(said), "Waits for: Theo picks the name");
  eq([text(unknown), unknown.className].join(" / "), "Waiting on you: reason not given / waits unknown");

  state.asks = { active: [], verified: [] };
  renderAsks();
  eq(askNodes["asks-count"].textContent, "none active");
  eq(text(askNodes["asks-status"]), "");
  eq(askBody.children.map((n) => n.textContent).join(), "No active asks.");

  const send = new Node("button");
  const event = { preventDefault() {}, target: { querySelector: () => send } };
  const submit = () => askNodes["ask-compose"].handlers.submit(event);
  const field = askNodes["ask-text"];
  let sent;
  answer = async (path, options) => {
    sent = [path, JSON.parse(options.body)];
    return { status: 409, json: async () => ({ ok: false, detail: "empty text" }) };
  };
  field.value = "  Keep every word\\n of a long ask  ";
  await submit();
  eq(JSON.stringify(sent), JSON.stringify(["/api/asks", { text: "Keep every word\\n of a long ask" }]));
  eq(inputErrors.get("ask-compose"), "empty text");
  eq(field.value, "  Keep every word\\n of a long ask  ");
  let accept;
  let calls = 0;
  answer = () => { calls += 1; return new Promise((resolve) => { accept = resolve; }); };
  const sending = submit();
  eq(send.disabled, true);
  await submit();
  eq(calls, 1);
  field.value = "The next ask, typed while the first one is sending";
  accept({ status: 200, json: async () => ({ ok: true, detail: "Ask #8 recorded and sent to aide" }) });
  await sending;
  eq(field.value, "The next ask, typed while the first one is sending");
  answer = async () => ({ status: 200, json: async () => ({ ok: true, detail: "Ask #9 recorded and sent to aide" }) });
  await submit();
  eq(askNodes["ask-recorded"].textContent, "Ask #9 recorded and sent to aide");
  eq(inputErrors.has("ask-compose"), false);
  eq(field.value, "");
  eq(send.disabled, false);

  let submitted = 0;
  let prevented = false;
  askNodes["ask-compose"].requestSubmit = () => { submitted += 1; };
  field.handlers.keydown({ key: "Enter", ctrlKey: true, preventDefault: () => { prevented = true; } });
  eq([submitted, prevented].join(), "1,true");
  field.handlers.keydown({ key: "Enter", preventDefault: () => { prevented = false; } });
  eq([submitted, prevented].join(), "1,true");
  console.log("asks checks done");
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_asks_bar_counts_each_status_and_a_sent_ask_shows_it_was_recorded(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + ASK_NODES + script.group(1) + CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
    assert "asks checks done" in done.stdout
