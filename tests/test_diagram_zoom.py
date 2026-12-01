import json
from pathlib import Path

from test_doc_style import run_node

from bridge.doc_nav import convert_page_to_zoomable, remove_injected_parts

WEB = Path(__file__).parent.parent / "src/bridge/web"
PAGE = b"<!doctype html><html><head></head><body><h1>Plan</h1></body></html>"
TAG = '<script data-bridge-added="zoom">'


def test_the_zoom_goes_in_once_before_the_last_body_end_and_inline() -> None:
    served = convert_page_to_zoomable(PAGE).decode()
    assert served.count(TAG) == 1
    assert served.index(TAG) < served.rindex("</body>")
    assert "</script" not in (WEB / "diagram-zoom.js").read_text().lower()
    assert convert_page_to_zoomable(b"<p>no body tag</p>").decode().startswith("<p>no body tag</p>" + TAG)


def test_a_copy_saved_from_the_browser_loses_the_zoom_and_its_buttons() -> None:
    live = (
        convert_page_to_zoomable(PAGE)
        .decode()
        .replace(
            "<h1>Plan</h1>",
            '<h1>Plan</h1><svg width="400"></svg><button class="bdz-btn" data-bridge-added="zoom">x</button>',
        )
    )
    bare, found = remove_injected_parts(live)
    assert bare == PAGE.decode().replace("<h1>Plan</h1>", '<h1>Plan</h1><svg width="400"></svg>')
    assert found == ["the diagram zoom"]


DOM = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const docListeners = {};
class El {
  constructor(tag, size) {
    this.tagName = tag.toUpperCase(); this.size = size || [0, 0]; this.attrs = {};
    this.style = { setProperty(k, v) { this[k] = v; } };
    this.listeners = {}; this.children = []; this.parentElement = null; this.isConnected = true; this.className = "";
  }
  get classList() {
    const el = this, names = () => el.className.split(" ").filter(Boolean);
    return { add: (n) => { if (!names().includes(n)) el.className = [...names(), n].join(" "); },
      remove: (n) => { el.className = names().filter((m) => m !== n).join(" "); } };
  }
  getBoundingClientRect() { return { left: 0, top: 0, right: this.size[0], bottom: this.size[1],
    width: this.size[0], height: this.size[1] }; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  closest(sel) {
    for (let at = this; at; at = at.parentElement) {
      if (sel.includes("[data-bridge-added]") && "data-bridge-added" in at.attrs) return at;
      if (sel.split(",").includes(at.tagName.toLowerCase())) return at;
    }
    return null;
  }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  fire(type, extra) {
    const e = { type, target: this, preventDefault() {}, stopPropagation() {}, ...extra };
    for (const fn of this.listeners[type] || []) fn(e);
  }
  appendChild(child) { child.parentElement = this; child.isConnected = true; this.children.push(child); return child; }
  insertAdjacentElement(_, el) { this.parentElement.appendChild(el); }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.isConnected = false;
  }
  cloneNode() {
    const copy = new El(this.tagName, this.size);
    copy.fill = this.fill;
    for (const c of this.children) copy.appendChild(c.cloneNode());
    return copy;
  }
  focus() { focused = this; }
  setPointerCapture() {}
}
let focused = null;
const head = new El("head"), body = new El("body"), root = new El("html");
const all = () => { const out = []; const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } };
  walk(body); return out; };
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.innerWidth = 1200; globalThis.innerHeight = 800;
globalThis.getComputedStyle = (el) => ({ backgroundColor: "rgb(255, 255, 255)", color: "#1a1a1a", font: "16px serif",
  getPropertyValue: (name) => name === "fill" ? el.fill || "" : "" });
globalThis.MutationObserver = class { constructor(fn) { observed = fn; } observe() {} };
let observed = null;
globalThis.document = {
  readyState: "complete", head, body, documentElement: root,
  createElement: (tag) => new El(tag),
  addEventListener: (type, fn) => { (docListeners[type] ||= []).push(fn); },
  removeEventListener: (type, fn) => { docListeners[type] = (docListeners[type] || []).filter((f) => f !== fn); },
  querySelectorAll: (sel) => all().filter((n) => sel.split(",").includes(n.tagName.toLowerCase())),
};
const buttons = () => all().filter((n) => n.className.includes("bdz-btn"));
const overlay = () => all().find((n) => n.className.includes("bdz-overlay"));
"""

CHECKS = """
const big = body.appendChild(new El("svg", [640, 320]));
const icon = body.appendChild(new El("svg", [24, 24]));
const tall = body.appendChild(new El("img", [120, 300]));
const nested = big.appendChild(new El("svg", [500, 300]));
// A page rule such as ".figure rect" gives this part its colour; the full-window copy keeps it.
nested.fill = "rgb(200, 30, 30)";
eval(SCRIPT);
eval(SCRIPT);
eq(buttons().length, 2);
eq(buttons()[0].parentElement, body);
eq(buttons()[0].getAttribute("aria-label"), "Maximize diagram");

// Mermaid renders after load: the observer finds the new diagram.
const late = body.appendChild(new El("svg", [800, 400]));
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
eq(buttons().length, 3);

const button = buttons()[0];
button.fire("click");
const shown = overlay();
if (!shown) throw new Error("no overlay");
eq(focused.getAttribute("aria-label"), "Close");
eq(shown.children[0].children[0].children[0].style.fill, "rgb(200, 30, 30)");
// With pinpoint open over the view, its own Esc and Tab are left to it.
globalThis.bridgePinpointOpen = true;
for (const fn of docListeners.keydown) fn({ key: "Escape", preventDefault() {}, stopPropagation() {} });
if (!overlay()) throw new Error("Esc for pinpoint closed the view");
globalThis.bridgePinpointOpen = false;
for (const fn of docListeners.keydown) fn({ key: "Escape", preventDefault() {}, stopPropagation() {} });
eq(overlay(), undefined);
eq(focused, button);
eq(docListeners.keydown.length, 0);

// The close button closes too, and a diagram that left the page takes its button with it.
button.fire("click");
overlay().children.find((n) => n.className === "bdz-close").fire("click");
eq(overlay(), undefined);
late.remove();
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
eq(buttons().length, 2);
"""


def test_a_large_diagram_gets_a_button_that_opens_and_closes_the_full_window_view(tmp_path: Path) -> None:
    script = json.dumps((WEB / "diagram-zoom.js").read_text())
    tail = "})().catch((e) => { console.error(e.stack); process.exit(1); });"
    run_node(tmp_path, f"const SCRIPT = {script};\n{DOM}\n(async () => {{\n{CHECKS}\n{tail}")
