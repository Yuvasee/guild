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
    this.tagName = tag.toUpperCase(); this.nodeType = 1; this.size = size || [0, 0]; this.attrs = {};
    this.style = { setProperty(k, v) { this[k] = v; } };
    this.listeners = {}; this.children = []; this.parentElement = null; this.isConnected = true; this.className = "";
  }
  get classList() {
    const el = this, names = () => el.className.split(" ").filter(Boolean);
    return { add: (n) => { if (!names().includes(n)) el.className = [...names(), n].join(" "); },
      remove: (n) => { el.className = names().filter((m) => m !== n).join(" "); } };
  }
  // A diagram sits where the test puts it; a button where its left and top put it.
  getBoundingClientRect() {
    const x = this.x ?? (parseFloat(this.style.left) || 0), y = this.y ?? (parseFloat(this.style.top) || 0);
    const [w, h] = this.size;
    return { left: x, top: y, right: x + w, bottom: y + h, width: w, height: h };
  }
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
    copy.computed = this.computed;
    for (const c of this.children) copy.appendChild(c.cloneNode());
    return copy;
  }
  focus() { focused = this; document.activeElement = this; }
  setPointerCapture() {}
  checkVisibility(options) { return !this.folded && !(options?.visibilityProperty && this.invisible) &&
    !(options?.opacityProperty && this.transparent); }
}
let focused = null;
const head = new El("head"), body = new El("body", [2000, 5000]), root = new El("html");
const all = () => { const out = []; const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } };
  walk(body); return out; };
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.innerWidth = 1200; globalThis.innerHeight = 800;
globalThis.getComputedStyle = (el) => ({ backgroundColor: el.bg || "rgb(255, 255, 255)", color: "#1a1a1a",
  font: "16px serif", getPropertyValue: (name) => (el.computed || {})[name] || "" });
globalThis.MutationObserver = class { constructor(fn) { observed = fn; } observe() {} };
let observed = null;
globalThis.document = {
  readyState: "complete", head, body, documentElement: root,
  createElement: (tag) => new El(tag),
  addEventListener: (type, fn) => { (docListeners[type] ||= []).push(fn); },
  removeEventListener: (type, fn) => { docListeners[type] = (docListeners[type] || []).filter((f) => f !== fn); },
  querySelectorAll: (sel) => all().filter((n) =>
    sel === ".bdz-btn" ? n.className.includes("bdz-btn") : sel.split(",").includes(n.tagName.toLowerCase())),
};
const buttons = () => all().filter((n) => n.className.includes("bdz-btn"));
const overlay = () => all().find((n) => n.className.includes("bdz-overlay"));
"""

CHECKS = """
const big = body.appendChild(new El("svg", [640, 320]));
big.y = 100;
const icon = body.appendChild(new El("svg", [24, 24]));
const tall = body.appendChild(new El("img", [120, 300]));
const nested = big.appendChild(new El("svg", [500, 300]));
// Rules such as ".figure rect" give this part its colour, arrowhead and alignment; the full-window copy keeps them.
nested.computed = { fill: "rgb(200, 30, 30)", "marker-end": 'url("#arrow")', "text-anchor": "middle" };
const hiddenPart = nested.appendChild(new El("rect", [10, 10]));
hiddenPart.computed = { display: "none" };
eval(SCRIPT);
eval(SCRIPT);
eq(buttons().length, 2);
eq(buttons()[0].parentElement, body);
eq(buttons()[0].getAttribute("aria-label"), "Maximize diagram");
eq(buttons()[0].style.top, "108px");
eq(buttons()[0].style.left, "632px");

// Mermaid renders after load, in a scratch element whose HTML it then copies into the page with our button in it:
// the copied button, which does nothing, goes, and the diagram has one working button.
const scratch = body.appendChild(new El("div", [800, 400]));
scratch.appendChild(new El("svg", [800, 400]));
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
eq(buttons().length, 3);
scratch.remove();
const pre = body.appendChild(new El("pre", [800, 400]));
const late = pre.appendChild(new El("svg", [800, 400]));
const copied = pre.appendChild(new El("button"));
copied.className = "bdz-btn";
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
eq(copied.isConnected, false);
const lateButtons = buttons().filter((b) => b.parentElement === pre);
eq(lateButtons.length, 1);
lateButtons[0].fire("click");
if (!overlay()) throw new Error("the diagram's one button opens nothing");
overlay().children.find((n) => n.className === "bdz-close").fire("click");
eq(buttons().length, 3);

// A fold opened above moves the diagram down; its button follows.
big.y = 600;
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
eq(buttons()[0].style.top, "608px");

const button = buttons()[0];
button.fire("click");
const shown = overlay();
if (!shown) throw new Error("no overlay");
eq(focused.getAttribute("aria-label"), "Close");
const part = shown.children[0].children[0].children[0];
eq(part.style.fill, "rgb(200, 30, 30)");
eq(part.style["marker-end"], 'url("#arrow")');
eq(part.style["text-anchor"], "middle");
eq(part.children[0].style.display, "none");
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

// An image's copy cannot be dragged out by the browser, which would end the pan.
const imageButton = buttons()[1]; // the 120x300 image's, found after the svg's
imageButton.fire("click");
eq(overlay().children[0].children[0].draggable, false);
let cancelled = false;
overlay().fire("dragstart", { preventDefault() { cancelled = true; } });
eq(cancelled, true);
overlay().children.find((n) => n.className === "bdz-close").fire("click");

// In a figure with a light tint the view takes the page's opaque background, so the page does not show through.
const figure = body.appendChild(new El("figure", [700, 400]));
figure.bg = "rgba(110, 118, 129, 0.085)";
const tinted = figure.appendChild(new El("svg", [640, 320]));
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
const tintedButton = buttons().find((b) => b.parentElement === figure);
tintedButton.fire("click");
eq(overlay().style.background, "rgb(255, 255, 255)");
overlay().children.find((n) => n.className === "bdz-close").fire("click");

const rescan = async () => {
  observed([{ target: body }]);
  await new Promise((done) => setTimeout(done, 200));
};

// Scrolling the figure sideways moves its diagram; the button follows to the figure's visible edge.
eq(tintedButton.style.left, "632px");
tinted.x = -200;
for (const fn of docListeners.scroll) fn({ target: figure });
await new Promise((done) => setTimeout(done, 200));
eq(tintedButton.style.left, "432px");
tinted.x = 0;

// A diagram hidden after it got a button (a fold closed) keeps that one button, hidden, and it opens nothing.
for (let i = 0; i < 3; i++) {
  tinted.size = [0, 0];
  await rescan();
  eq(tintedButton.hidden, true);
  tintedButton.fire("click");
  eq(overlay(), undefined);
  tinted.size = [640, 320];
  await rescan();
  eq(tintedButton.hidden, false);
}
eq(buttons().filter((b) => b.parentElement === figure).length, 1);
eq(tinted.listeners.pointerenter.length, 1);

// Two fingers moving 100 px right together, apart by the same distance, move the diagram 100 px right.
tintedButton.fire("click");
const view = overlay(), stage = view.children[0];
const at = () => stage.style.transform.replace(/[^0-9.,-]+/g, " ").trim().split(/[ ,]+/).map(Number);
const [x0, , s0] = at();
const finger = (type, pointerId, clientX) => view.fire(type, { pointerId, clientX, clientY: 300, target: view });
finger("pointerdown", 1, 400);
finger("pointerdown", 2, 500);
for (let step = 1; step <= 10; step++) {
  finger("pointermove", 2, 500 + step * 10);
  finger("pointermove", 1, 400 + step * 10);
}
const [x1, , s1] = at();
eq(Math.round(x1 - x0), 100);
eq(Math.round(s1 * 1000), Math.round(s0 * 1000));
"""

STEP_CHECKS = """
const images = [1, 2, 3].map(() => body.appendChild(new El("img", [400, 300])));
new Function(SCRIPT)();
const view = () => all().filter((n) => n.className === "bdz-overlay");
const part = (name) => view()[0].children.find((n) => n.className === name);
const shownCopy = () => part("bdz-stage").children[0];
images.forEach((img, i) => { img.computed = {}; img.naturalWidth = 400 + i; img.naturalHeight = 300; });
const key = (name, extra) => {
  for (const fn of [...docListeners.keydown]) fn({ key: name, preventDefault() {}, stopPropagation() {}, ...extra });
};
const check = (n) => {
  eq(view().length, 1);
  eq(shownCopy().style.width, 399 + n + "px");
  eq(part("bdz-hint").textContent.startsWith(n + " / 3 · "), true);
  eq(part("bdz-prev").disabled, n === 1);
  eq(part("bdz-next").disabled, n === 3);
};
buttons()[1].fire("click");
check(2);
part("bdz-next").fire("click");
check(3);
key("ArrowRight");
check(3);
key("ArrowLeft");
check(2);
key("ArrowLeft", { altKey: true });
check(2);
key("ArrowLeft");
check(1);
key("Tab");
eq(focused.className, "bdz-next");
eq(docListeners.keydown.length, 1);
key("Escape");
eq(view().length, 0);
eq(focused, buttons()[0]);

// A diagram in a closed fold keeps its size in Chrome, as an invisible one does, and each is skipped.
for (const why of ["folded", "invisible", "transparent"]) {
  images[1][why] = true;
  buttons()[0].fire("click");
  eq(part("bdz-hint").textContent.startsWith("1 / 2 · "), true);
  key("Escape");
  images[1][why] = false;
}

// A hidden diagram is skipped, and the only one left has nothing to step to.
images[1].size = [0, 0];
buttons()[0].fire("click");
part("bdz-next").fire("click");
eq(shownCopy().style.width, "402px");
eq(part("bdz-hint").textContent.startsWith("2 / 2 · "), true);
key("Escape");
images[2].size = [0, 0];
buttons()[0].fire("click");
eq(part("bdz-prev").hidden, true);
eq(part("bdz-next").hidden, true);
eq(part("bdz-hint").textContent.startsWith("Drag to pan"), true);

// An image that loads while the view is open joins the count and can be stepped to.
images[2].size = [400, 300];
observed([{ target: body }]);
await new Promise((done) => setTimeout(done, 200));
eq(part("bdz-next").hidden, false);
eq(part("bdz-next").disabled, false);
eq(part("bdz-hint").textContent.startsWith("1 / 2 · "), true);
"""


def run_zoom_checks(tmp_path: Path, checks: str) -> None:
    script = json.dumps((WEB / "diagram-zoom.js").read_text())
    tail = "})().catch((e) => { console.error(e.stack); process.exit(1); });"
    run_node(tmp_path, f"const SCRIPT = {script};\n{DOM}\n(async () => {{\n{checks}\n{tail}")


def test_the_full_window_view_steps_through_the_shown_diagrams_in_page_order(tmp_path: Path) -> None:
    run_zoom_checks(tmp_path, STEP_CHECKS)


def test_a_large_diagram_gets_a_button_that_opens_and_closes_the_full_window_view(tmp_path: Path) -> None:
    run_zoom_checks(tmp_path, CHECKS)
