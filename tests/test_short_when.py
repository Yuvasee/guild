import re
import shutil
from pathlib import Path

import pytest
from test_doc_style import run_node
from test_page_input_errors import DOM

PAGE = Path(__file__).parent.parent / "src/bridge/web/guild.html"

CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
// Local-time constructors, so the checks hold in any timezone. 2026-12-02 is a Wednesday.
const YEAR = 2026;
const at = (m, d, h, min, y = YEAR) => new Date(y, m - 1, d, h, min).getTime();
const now = at(12, 2, 14, 5);
eq(formatShortWhen(at(12, 2, 14, 5), now), "14:05");
eq(formatShortWhen(at(12, 2, 0, 3), now), "00:03");
eq(formatShortWhen(at(12, 2, 23, 59), now), "23:59");
eq(formatShortWhen(at(12, 1, 23, 59), now), "Yesterday 23:59");
eq(formatShortWhen(at(11, 29, 9, 7), now), "Sun 09:07");
eq(formatShortWhen(at(11, 26, 9, 7), now), "Thu 09:07");
eq(formatShortWhen(at(11, 25, 9, 7), now), "25 Nov 09:07");
eq(formatShortWhen(at(11, 22, 14, 5), now), "22 Nov 14:05");
eq(formatShortWhen(at(9, 3, 14, 5), now), "3 Sep 14:05");
eq(formatShortWhen(at(12, 30, 14, 5, YEAR - 1), now), "30 Dec " + (YEAR - 1) + " 14:05");

state.now = now;
const need = { type: "post", id: 7, text: "Ship v2?", urgent: false, card: null, sections: [], options: ["Ship"],
               question_ref: "Q#7", from: "alex", kind: "decision", at: at(12, 2, 23, 50), links: [] };
const label = find(renderNeedFoot(need), (n) => n.className === "short-when");
const realNow = Date.now;
Date.now = () => at(12, 2, 23, 55);
refreshShortWhens();
eq(label.textContent, "23:50");
Date.now = () => at(12, 3, 0, 1);
refreshShortWhens();
eq(label.textContent, "Yesterday 23:50");
Date.now = realNow;
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_question_time_reads_as_clock_yesterday_weekday_or_date_and_rolls_over_at_midnight(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    run_node(tmp_path, DOM + script.group(1) + CHECKS)


CARD_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const at = new Date(2026, 11, 2, 9, 30).getTime();
state.now = at;
Date.now = () => at;
const labels = (card) => {
  const found = [];
  const walk = (node) => {
    if (node.className === "short-when") found.push(node.textContent);
    (node.children || []).forEach(walk);
  };
  walk(card);
  return found;
};
const base = { type: "post", id: 7, text: "Ship v2?", question_ref: "Q#7", from: "alex", kind: "decision", at,
               links: [] };
const delivering = renderDeliveringCard({ ...base, answer: "yes", answer_to: "alex", delivering: true });
eq(labels(delivering).length, 1);
const draft = renderColleagueDraftCard({
  ...base,
  colleague: { url: "https://x/1", author: "mira", review: "", label: "PR", quote: "", draft: "ok", note: "n",
               status: "open" },
});
eq(labels(draft).length, 1);
const draftMeta = find(draft, (n) => n.className === "meta");
const plain = (card) => find(card, (n) => n.className === "meta").children.map((c) => c.text || c.textContent).join("");
eq(plain(renderNeedCard({ type: "watcher", path: "/w", text: "devbox: login needed", at })), "failed 09:30");
eq(plain(renderNeedCard({ type: "lead-down", lead: "Boris", surface: "s", text: "Boris is down", at })),
   "last active 09:30");
eq(find(renderNeedCard({ type: "lead-down", lead: "Boris", surface: "s", text: "x" }), (n) => n.className === "meta"),
   undefined);
eq(draftMeta.children.map((c) => c.text || c.textContent).join("").includes("drafted this "), true);
eq(draftMeta.children.map((c) => c.text || c.textContent).join("").includes(" ago"), false);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_colleague_and_delivering_question_cards_show_the_short_time(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    run_node(tmp_path, DOM + script.group(1) + CARD_CHECKS)
