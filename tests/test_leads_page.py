import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).parent.parent / "src/bridge/web/guild.html"

# Just enough DOM for the Leads page: nodes keep their children, classes, text and open state.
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
const nodes = { "leads-note": new Node("span"), "nav-leads": new Node("a"), "leads-list": new Node("div"),
                sections: new Node("nav"), laptop: new Node("details"),
                "brand-name": new Node("span") };
nodes.laptop.append(new Node("summary"), new Node("div"));
globalThis.document = new Proxy({
  createElement: (tag) => new Node(tag),
  getElementById: (id) => nodes[id] || stub(),
  querySelectorAll: () => [],
  body: { dataset: { page: "leads" } },
}, { get: (target, key) => key in target ? target[key] : stub() });
globalThis.window = { innerHeight: 800, scrollY: 0 };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.fetch = () => new Promise(() => {});
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
globalThis.requestAnimationFrame = () => 0;
globalThis.CSS = { escape: (s) => s };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => "red" });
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
  { name: "ottar", display_name: "Ottar", state: "working", focus, holds: [],
    workers: [worker("Glaze tests", "mixing the blue batch"), worker("Shelf fix", null)], worker_count: 2,
    worker_cap: 4, work: [work("Older kiln plan", 100), work("Newest kiln plan", 300), work("Middle plan", 200)] },
  { name: "pella", display_name: "Pella", state: "stuck", why: "no live session", focus: null,
    holds: [], workers: [], worker_count: 0, worker_cap: 4, work: [] },
];
state.leads = leads("firing the second kiln");
renderLeads();
const list = nodes["leads-list"];
eq(text(nodes["leads-note"]), "2 team leads · 1 working · 1 stuck");
eq(text(nodes["nav-leads"]), "Leads · 1 stuck");
eq(list.children.length, 2);
const [ottar, pella] = list.children;
const focus = all(ottar, "focus")[0];
eq(text(focus), "firing the second kiln");
eq(focus.title, "firing the second kiln");
eq(all(ottar, "worker").map((line) => text(all(line, "task")[0])).join(), "Glaze tests,Shelf fix");
eq(text(all(pella, "word")[0]), "stuck");
eq(text(all(pella, "quiet")[0]), "No assignments");

// A dialog open in a worker's tab shows on that worker; neither the bar nor the tab's title says stuck for it.
lastUpdate = Date.now();
state.needs = [];
const dialog = { ...worker("Glaze tests", null), state: "stuck", why: "a dialog has been open in its tab for 6 min" };
const resting = { ...leads(null)[0], state: "rest", why: "turn ended", workers: [dialog] };
state.leads = [resting];
renderLeads();
renderVerdict();
eq(text(nodes["nav-leads"]), "Leads");
eq(document.title, "Guild");
eq(all(list.children[0], "dot").map((mark) => mark.className.includes("stuck")).join(), "false,true");
state.leads = [resting, leads(null)[1]];
renderLeads();
renderVerdict();
eq(text(nodes["nav-leads"]), "Leads · 1 stuck");
eq(document.title, "stuck · Guild");
eq(text(nodes["brand-name"]), "Guild");
// A second Guild's page says whose it is, also when its service stops answering.
state.guild_name = "demo";
renderVerdict();
eq(document.title, "stuck · Guild · demo");
eq(text(nodes["brand-name"]), "Guild · demo");
offline = true;
renderVerdict();
eq(document.title, "Guild · demo");
offline = false;
delete state.guild_name;
state.leads = leads("firing the second kiln");
renderLeads();

const fold = all(list.children[0], "work")[0];
eq(fold.tag, "details");
eq(fold.open, false);
eq(text(fold.children[0]), "3 assignments");
const plans = all(fold, "chunk").map((chunk) => text(all(chunk, "what")[0]));
eq(plans.join(), "Newest kiln plan,Middle plan,Older kiln plan");

// The owner unfolds a lead's assignments; the next poll brings a new focus.
fold.open = true;
fold.ontoggle();
state.leads = leads("cooling the second kiln");
renderLeads();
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

// A low disk warning sits on the Leads page, so the Leads link in the bar carries it.
state.disk = { free: 20e9, total: 500e9, used_pct: 96, at: 0, low: true };
renderLaptop();
eq(nodes["nav-leads"].classList.contains("laptop-bad"), true);
state.disk = { ...state.disk, free: 200e9, used_pct: 60, low: false };
renderLaptop();
eq(nodes["nav-leads"].classList.contains("laptop-bad"), false);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_leads_page_lists_focus_and_workers_folds_work_and_keeps_its_state_on_refresh(tmp_path: Path) -> None:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + script.group(1) + CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
