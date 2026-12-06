import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).parent.parent / "src/bridge/web/guild.html"

# Just enough DOM for the Leads menu: nodes keep their children, classes, text and open state.
DOM = """
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.className = "";
    this.textContent = ""; this.title = ""; this.hidden = false; this.open = false; this.scrollTop = 0; }
  get classList() {
    const names = () => this.className.split(" ").filter(Boolean);
    const toggle = (n, on) => { this.className = [...names().filter((m) => m !== n), ...(on ? [n] : [])].join(" "); };
    return { contains: (n) => names().includes(n), toggle, add: () => {}, remove: () => {} };
  }
  append(...nodes) { for (const n of nodes) this.children.push(typeof n === "string" ? { text: n } : n); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  prepend() {}
  setAttribute() {}
  addEventListener() {}
  getBoundingClientRect() { return { top: 0, bottom: 40, right: 0 }; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}
const stub = () => new Proxy(function () {}, {
  get: (target, key) => key === Symbol.toPrimitive ? () => "" : (key in target ? target[key] : stub()),
  set: () => true,
  apply: () => stub(),
});
const nodes = { leads: new Node("details"), "leads-list": new Node("div"), sections: new Node("nav"),
                laptop: new Node("details") };
nodes.leads.append(new Node("summary"), new Node("div"));
nodes.laptop.append(new Node("summary"), new Node("div"));
globalThis.document = new Proxy({
  createElement: (tag) => new Node(tag),
  getElementById: (id) => nodes[id] || stub(),
  querySelectorAll: () => [],
}, { get: (target, key) => key in target ? target[key] : stub() });
globalThis.window = { innerHeight: 800, scrollY: 0 };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.fetch = () => new Promise(() => {});
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
globalThis.requestAnimationFrame = () => 0;
globalThis.CSS = { escape: (s) => s };
Date.now = () => 1_800_000_000_000;
const text = (node) => (node.text || "") + (node.textContent || "") + (node.children || []).map(text).join("");
const all = (node, cls) => [...(node.classList && node.classList.contains(cls) ? [node] : []),
                            ...(node.children || []).flatMap((child) => all(child, cls))];
"""

CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
state.now = Date.now();
const worker = (task, focus) => ({ task, focus, state: "working", surface: "s-" + task, holds: [] });
const work = (name, set_at) => ({ lead: "ottar", name, about: "", links: [], set_at, from_queue: false });
const leads = (focus) => [
  { name: "ottar", display_name: "Ottar", tab_name: "Ottar · Kilns", state: "working", focus, holds: [],
    workers: [worker("Glaze tests", "mixing the blue batch"), worker("Shelf fix", null)], worker_count: 2,
    worker_cap: 4, work: [work("Older kiln plan", 100), work("Newest kiln plan", 300), work("Middle plan", 200)] },
  { name: "pella", display_name: "Pella", tab_name: "Pella", state: "stuck", why: "no live session", focus: null,
    holds: [], workers: [], worker_count: 0, worker_cap: 4, work: [] },
];
state.leads = leads("firing the second kiln");
renderLeads();
const menu = nodes.leads;
const panel = menu.children[1];
const list = nodes["leads-list"];
eq(text(menu.children[0]), "Leads · 1 working · 1 stuck ▾");
eq(list.children.length, 2);
const [ottar, pella] = list.children;
const focus = all(ottar, "focus")[0];
eq(text(focus), "firing the second kiln");
eq(focus.title, "firing the second kiln");
eq(all(ottar, "worker").map((line) => text(all(line, "task")[0])).join(), "Glaze tests,Shelf fix");
eq(text(all(pella, "word")[0]), "stuck");
eq(text(all(pella, "quiet")[0]), "No assignments");

const fold = all(ottar, "work")[0];
eq(fold.tag, "details");
eq(fold.open, false);
eq(text(fold.children[0]), "3 assignments");
const plans = all(fold, "chunk").map((chunk) => text(all(chunk, "what")[0]));
eq(plans.join(), "Newest kiln plan,Middle plan,Older kiln plan");

// The owner opens the menu, unfolds a lead's assignments and scrolls; the next poll brings a new focus.
menu.open = true;
fold.open = true;
fold.ontoggle();
panel.scrollTop = 120;
state.leads = leads("cooling the second kiln");
renderLeads();
eq(menu.open, true);
eq(panel.scrollTop, 120);
const again = list.children[0];
eq(text(all(again, "focus")[0]), "cooling the second kiln");
const foldAgain = all(again, "work")[0];
eq(foldAgain.open, true);
foldAgain.open = false;
foldAgain.ontoggle();
renderLeads();
state.leads = leads("glazing");
renderLeads();
eq(all(list.children[0], "work")[0].open, false);

// Opened, the panel sits under the bar and never runs past the window's bottom.
placeBarPanels();
eq(panel.style.top, "46px");
eq(panel.style.maxHeight, "742px");
// A low disk warning sits in the closed menu, so the menu's button carries it.
state.disk = { free: 20e9, total: 500e9, used_pct: 96, at: 0, low: true };
renderLaptop();
eq(menu.classList.contains("laptop-bad"), true);
state.disk = { ...state.disk, free: 200e9, used_pct: 60, low: false };
renderLaptop();
eq(menu.classList.contains("laptop-bad"), false);

window.innerHeight = 30;
placeBarPanels();
eq(panel.style.maxHeight, "0px");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_leads_menu_lists_focus_and_workers_folds_work_and_keeps_its_state_on_refresh(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + script.group(1) + CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr


def test_leads_open_from_the_sticky_bar_and_the_page_has_no_leads_section() -> None:
    page = PAGE.read_text()
    bar = re.search(r'<nav id="sections".*?</nav>', page, re.S)
    assert bar is not None and '<details id="leads" class="pop">' in bar.group(0)
    assert '<details id="laptop"' in bar.group(0)
    assert '<section id="leads"' not in page


# Pinned's frame of the dashboard: the page shows only its panels, sizes nothing itself and tells Pinned the height.
IN_PINNED_FRAME = """
const posted = [];
const listeners = [];
const htmlClasses = [];
const headAdded = [];
globalThis.location = { hash: "#bar-panels", origin: "http://127.0.0.1:8765" };
window.parent = { postMessage: (data, origin) => posted.push({ data, origin }) };
globalThis.ResizeObserver = class { observe() {} };
globalThis.MutationObserver = class { observe() {} };
document.documentElement = { classList: { add: (name) => htmlClasses.push(name) } };
document.head = { append: (node) => headAdded.push(node) };
document.addEventListener = (type, listener) => listeners.push({ type, listener });
nodes["more-sections"] = new Node("details");
nodes["more-sections"].append(new Node("summary"), new Node("div"));
"""

FRAME_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
eq(htmlClasses.join(), "bar-panels");
eq(headAdded[0].target, "_top");
eq(Boolean(window.bridgePinpoint), true);
const panel = nodes.leads.children[1];
nodes.leads.open = true;
panel.scrollHeight = 312;
placeBarPanels();
eq(JSON.stringify(posted.at(-1)), JSON.stringify({ data: { barPanelHeight: 312 }, origin: "http://127.0.0.1:8765" }));
eq(panel.style.top, undefined);
nodes.leads.open = false;
placeBarPanels();
eq(posted.at(-1).data.barPanelHeight, 0);
for (const { type, listener } of listeners) if (type === "keydown") listener({ key: "Escape" });
eq(JSON.stringify(posted.at(-1).data), JSON.stringify({ barPanelClose: true }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_in_pinneds_frame_the_dashboard_reports_its_open_panels_height_and_escape(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + IN_PINNED_FRAME + script.group(1) + FRAME_CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
