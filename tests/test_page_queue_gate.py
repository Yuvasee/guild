import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_page_input_errors import DOM, PAGE

CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
Date.now = () => 1_000_000_000;
state.now = 1_000_000_000;
state.reviews = { prs: [] };
const DAY = 86400000;
const pr = (more) => ({ ref: "o/r#1", label: "r#1", url: "u", title: "A title", group: "drafts",
  draft: true, holds: ["draft"], held_since: state.now - 15 * DAY, waiting_days: 15, first_seen_at: 0, draft_days: 20,
  holds_why: "", group_why: "why", repo: "o/r", number: 1,
  restricted: [], approvers: [], resolve_threads: [], loc: 5, lead: "x", owner: "x", ...more });
const cell = (row) => row.children.find((n) => n.classList.contains("pr"));
const text = (node) => node.children.map((c) => c.text ?? c.textContent ?? "").join("");
const mark = (more) => cell(renderQueueTableRow(pr(more))).children.find((n) => n.className === "mark hold");
eq(mark({}).textContent, "draft, open 20d", "a draft shows how long it is open");
const marks = (more) => cell(renderQueueTableRow(pr({ held: "held", held_why: "", held_by: "ana", held_at: 0, ...more })))
  .children.filter((n) => (n.className || "").startsWith("mark")).map((n) => n.className).join();
eq(marks({}), "mark hold,mark", "a draft's age comes before other marks, so a narrow cell does not cut it");
const badge = (more) => cell(renderQueueTableRow(pr(more))).children.find((n) => n.className === "waiting-long");
eq(badge({}), undefined, "no second day count beside a draft's");
const gated = { draft: false, draft_days: null, holds: ["CI failing"] };
eq(mark(gated).textContent, "CI failing", "same days as the waiting mark: age hidden");
eq(mark({ ...gated, held_since: state.now - 34 * 60000 }).textContent, "CI failing · 34m", "different age kept");
eq(mark({ ...gated, held_since: state.now - 7 * DAY }).textContent, "CI failing · 7d", "different day count kept");
eq(mark({ ...gated, waiting_days: null }).textContent, "CI failing · 15d", "no waiting mark: age kept");
console.log("queue gate checks done");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_in_progress_row_shows_gate_inline_and_how_long_a_draft_is_open(tmp_path: Path) -> None:
    html = PAGE.read_text()
    script = re.search(r"<script>(.*)</script>", html, re.S)
    assert script is not None
    assert not re.search(r"td\.pr \.mark\.hold \{[^}]*display: *block", html)
    path = tmp_path / "guild.js"
    path.write_text(DOM + script.group(1) + CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
    assert "queue gate checks done" in done.stdout
