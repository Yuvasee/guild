import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_page_input_errors import DOM, PAGE

# Questions and Answers sections with a box whose cards sit at fixed offsets; localStorage keeps what the page saves.
BOX_NODES = """
Date.now = () => 1_000_000;
const saved = { "bridge-full-boxes": JSON.stringify(["answers"]) };
globalThis.localStorage = { getItem: (key) => saved[key] ?? null, setItem: (key, value) => { saved[key] = value; } };
Node.prototype.addEventListener = function (type, handler) { (this.handlers ||= {})[type] = handler; };
const boxSections = {};
for (const id of ["needs", "answers"]) {
  const section = new Node("section");
  const body = new Node("div");
  body.clientHeight = 400;
  body.scrollTop = 0;
  for (let i = 0; i < 6; i++) body.children.push(Object.assign(new Node("div"), { offsetTop: i * 150 }));
  body.scrollHeight = 900;
  const parts = { ".body": body, ".box-toggle": new Node("button"), ".box-more": new Node("span") };
  section.querySelector = (selector) => parts[selector];
  boxSections[id] = section;
}
const pageById = document.getElementById;
document.getElementById = (id) => boxSections[id] || pageById(id);
"""

CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const [needs, answers] = [boxSections.needs, boxSections.answers];
const part = (section, selector) => section.querySelector(selector);
renderBoxes();
eq(part(needs, ".box-more").textContent, "3 more below");
eq(needs.className, "below");
eq(part(needs, ".box-toggle").textContent, "Show all");
eq(answers.className, "full");
eq(part(answers, ".box-more").textContent, "");
eq(part(answers, ".box-toggle").textContent, "Fit");

part(needs, ".body").scrollTop = 500;
part(needs, ".body").handlers.scroll();
eq(part(needs, ".box-more").textContent, "");
eq(needs.className, "");

part(needs, ".box-toggle").handlers.click();
eq(needs.className, "full");
eq(saved["bridge-full-boxes"], JSON.stringify(["answers", "needs"]));
renderBoxes();
eq(needs.className, "full");
part(answers, ".box-toggle").handlers.click();
eq(saved["bridge-full-boxes"], JSON.stringify(["needs"]));
eq(answers.className, "below");

const otherPostsRow = Object.assign(new Node("details"), { open: true, className: "other-posts", offsetTop: 300 });
const nestedCards = [0, 1, 2].map((i) => Object.assign(new Node("div"), { offsetTop: 300 + i * 150 }));
otherPostsRow.children.push(new Node("summary"), ...nestedCards);
part(answers, ".body").children = [Object.assign(new Node("div"), { offsetTop: 0 }), otherPostsRow];
renderBoxes();
eq(part(answers, ".box-more").textContent, "2 more below", "an open Other posts row counts its cards");
otherPostsRow.open = false;
renderBoxes();
eq(part(answers, ".box-more").textContent, "");
console.log("box checks done");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_questions_and_answers_boxes_count_what_is_below_and_keep_show_all(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + BOX_NODES + script.group(1) + CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
    assert "box checks done" in done.stdout
