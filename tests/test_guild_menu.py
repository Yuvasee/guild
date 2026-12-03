import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).parent.parent / "src/bridge/web/guild.html"

DOM = """
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.attributes = {};
    this.hidden = false; this.disabled = false; this.open = false; this.scrollTop = 0; this.offsetTop = 0;
    this.offsetHeight = 0; }
  setAttribute(k, v) { this.attributes[k] = v; }
  addEventListener() {}
  prepend() {}
  getBoundingClientRect() { return { top: 0, bottom: 40, right: 0 }; }
  matches(selector) { return selector === "details.pop" && this.tag === "details"; }
  closest() { return null; }
  querySelector(selector) { return selector === ".items" ? items : null; }
  querySelectorAll(selector) { return selector === ".items button" ? buttons : []; }
}
const stub = () => new Proxy(function () {}, {
  get: (target, key) => key === Symbol.toPrimitive ? () => "" : (key in target ? target[key] : stub()),
  set: () => true,
  apply: () => stub(),
});
const items = new Node("div");
items.offsetHeight = 40;
const buttons = ["spend", "resources", "hotspots", "chat"].map((show) => {
  const button = new Node("button");
  button.dataset.show = show;
  return button;
});
const nodes = { "more-sections": new Node("details"), spend: new Node("section"), resources: new Node("section"),
                hotspots: new Node("div"), sections: new Node("nav") };
nodes["more-sections"].children = [new Node("summary"), new Node("div")];
nodes.hotspots.offsetTop = 300;
const documentListeners = {};
globalThis.document = new Proxy({
  addEventListener: (type, listener) => { (documentListeners[type] ||= []).push(listener); },
  querySelectorAll: (selector) => selector === "#more-sections .items button" ? buttons
    : selector === "details.pop[open]" ? Object.values(nodes).filter((node) => node.tag === "details" && node.open)
    : [],
  createElement: (tag) => new Node(tag),
  getElementById: (id) => nodes[id] || stub(),
}, { get: (target, key) => key in target ? target[key] : stub() });
globalThis.window = { innerHeight: 800, scrollY: 0 };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.fetch = () => new Promise(() => {});
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
globalThis.requestAnimationFrame = () => 0;
globalThis.CSS = { escape: (s) => s };
Date.now = () => 1_800_000_000_000;
"""

CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const panel = nodes["more-sections"].children[1];
const pressed = () => buttons.filter((b) => b.attributes["aria-pressed"] === "true").map((b) => b.dataset.show).join();

showMoreSection("spend");
eq(panel.dataset.shown, "spend");
eq(pressed(), "spend");
eq(panel.scrollTop, 0);

// Hotspots are the end of Resources: their item shows Resources, scrolled to them under the item row.
showMoreSection("hotspots");
eq(panel.dataset.shown, "resources");
eq(pressed(), "hotspots");
eq(panel.scrollTop, 260);

showMoreSection("chat");
eq(panel.dataset.shown, "chat");
eq(panel.scrollTop, 0);

nodes.spend.hidden = true;
state.hotspots = { resources: [], pairs: [] };
renderMoreSectionItems();
eq(buttons.filter((b) => b.disabled).map((b) => b.dataset.show).join(), "spend,hotspots");
nodes.spend.hidden = false;
state.hotspots = { resources: [{ resource: "pr:acme/web#9", label: "web#9", count: 2 }], pairs: [] };
renderMoreSectionItems();
eq(buttons.filter((b) => b.disabled).length, 0);

nodes["more-sections"].open = true;
placeBarPanels();
eq(panel.style.top, "46px");
eq(panel.style.maxHeight, "742px");

// A chat control that rerenders on click is already detached (closest finds nothing), yet the menu stays open.
const click = (path) => {
  for (const listener of documentListeners.click) listener({ target: path[0], composedPath: () => path });
};
click([new Node("button"), panel, nodes["more-sections"]]);
eq(nodes["more-sections"].open, true);
click([new Node("main")]);
eq(nodes["more-sections"].open, false);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_menu_items_show_their_part_and_grey_out_when_it_is_empty(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + script.group(1) + CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr


def test_spend_resources_and_chat_live_in_the_bar_menu_not_the_page_body() -> None:
    page = PAGE.read_text()
    bar = re.search(r'<nav id="sections".*?</nav>', page, re.S)
    assert bar is not None
    menu = bar.group(0)
    assert '<details id="more-sections" class="pop"><summary>Menu ▾</summary>' in menu
    shows = re.findall(r'<button type="button" data-show="(\w+)"', menu)
    assert shows == ["spend", "resources", "hotspots", "chat"]
    for section in (
        '<section id="spend"',
        '<section id="resources"',
        '<section id="chat"',
        '<form class="compose" id="compose">',
    ):
        assert page.count(section) == 1 and section in menu, section
    assert "data-tab=" not in menu, "a section in the menu gets no tab in the bar"
    assert 'querySelectorAll("main section.section:not(#bar-end *)")' in page
