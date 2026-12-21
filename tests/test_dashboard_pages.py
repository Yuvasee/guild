import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from conftest import http_request
from test_page_input_errors import DOM, PAGE

PAGE_SECTIONS = {
    "main": ["top-pair", "queue", "colleagues"],
    "asks": ["asks"],
    "leads": ["leads"],
    "chat": ["chat"],
    "spend": ["spend", "subscriptions", "tokens"],
    "resources": ["resources"],
}
PATHS = {"/": "main", "/asks": "asks", "/leads": "leads", "/chat": "chat", "/spend": "spend", "/resources": "resources"}


class Outline(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.body_page = ""
        self.pages: dict[str, list[str]] = {}
        self.ids: list[str] = []
        self.links: list[str] = []
        self.tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = {name: value or "" for name, value in attrs}
        self.tags.append(tag)
        if tag == "body":
            self.body_page = found.get("data-page", "")
        if "id" in found:
            self.ids.append(found["id"])
        if tag == "section" or found.get("id") == "top-pair":
            self.pages.setdefault(found.get("data-page", ""), []).append(found["id"])
        if tag == "a" and "href" in found:
            self.links.append(found["href"])


def read_outline(html: str) -> Outline:
    outline = Outline()
    outline.feed(html)
    return outline


@pytest.mark.parametrize(("path", "page"), PATHS.items())
def test_each_page_path_serves_the_dashboard_marked_with_its_page(dashboard: str, path: str, page: str) -> None:
    outline = read_outline(http_request(dashboard + path))

    assert outline.body_page == page
    # Questions and Answers sit inside the main page's box, which carries its page.
    assert outline.pages == {**PAGE_SECTIONS, "": ["needs", "answers"]}
    assert [href for href in outline.links if href.startswith("/")] == [
        "/", "/asks", "/leads", "/chat", "/spend", "/resources", "/pinned", "/dreams", "/stats",
    ]  # fmt: skip


def test_an_unknown_page_path_is_not_the_dashboard(dashboard: str) -> None:
    http_request(dashboard + "/nowhere", expect=404)


def test_main_has_questions_answers_and_prs_with_no_asks_popups_or_show_all() -> None:
    outline = read_outline(PAGE.read_text())

    assert outline.pages["main"] == ["top-pair", "queue", "colleagues"]
    assert "asks" not in outline.pages["main"]
    assert not {"more-sections", "box-toggle"} & set(outline.ids)
    html = PAGE.read_text()
    assert "box-toggle" not in html and ">Show all</button>" not in html
    assert "pop" not in re.findall(r"<details[^>]*class=\"([^\"]*)\"", html)
    assert 'el("details", "pop")' not in html and "closePops" not in html and "details.pop" not in html
    assert "Team chat" not in html and "Hotspots</button>" not in html


ON_SPEND_PAGE = """
const parts = ["asks", "main", "spend", "spend", "resources"].map((page) => {
  const part = new Node("section"); part.dataset.page = page; return part;
});
const link = (page) => { const node = new Node("a"); node.dataset.page = page; return node; };
const links = ["main", "spend", "resources"].map(link);
document.body = { dataset: { page: "spend" } };
const allNodes = { "main > [data-page]": parts, "#sections > a[data-page]": links };
document.querySelectorAll = (selector) => allNodes[selector] || [];
"""

PAGE_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
eq(parts.map((part) => part.classList.contains("elsewhere")).join(), "true,true,false,false,true");
eq(links.map((node) => node.attributes["aria-current"] || "").join(), ",page,");
"""

CHIP_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const claude = { label: "Claude A", kind: "claude", week_pct: 68.4, resets: "Wed 02:00", resets_at: null,
                 machines: [{ machine: "laptop", tabs: ["Kiln", "Glaze"] }, { machine: "box", tabs: [] }] };
eq(limitChip(claude).text, "Claude A 68% · Wed 02:00");
eq(limitChip(claude).high, false);
eq(limitChip(claude).title, "Seen in the last 24 h:\\nlaptop: Kiln, Glaze\\nbox");
eq(limitChip({ ...claude, week_pct: 79.9 }).high, false);
eq(limitChip({ ...claude, week_pct: 80 }).high, true);
eq(limitChip({ ...claude, week_pct: 100 }).text, "Claude A 100% · Wed 02:00");
eq(limitChip({ ...claude, week_pct: 0 }).text, "Claude A 0% · Wed 02:00");
const unknown = { ...claude, week_pct: null, resets: null, machines: [] };
eq(limitChip(unknown).text, "Claude A unknown");
eq(limitChip(unknown).high, false);
eq(limitChip(unknown).title, "Seen in the last 24 h:\\nNot seen on any machine in the last 24 h");
const resetAt = new Date(2026, 11, 9, 2, 5).getTime();
const codex = { label: "Codex", kind: "codex", week_pct: 12, resets: null, resets_at: resetAt, machines: [] };
eq(limitChip(codex).text, "Codex 12% · Wed 02:05");

state.now = Date.now();
const nearlyFull = { ...claude, label: "Claude B", week_pct: 91 };
state.subscriptions = { items: [claude, nearlyFull, unknown], days: [], tokens: [] };
renderLimits();
const chips = document.getElementById("limits").children;
const shown = "Claude A 68% · Wed 02:00|Claude B 91% · Wed 02:00|Claude A unknown";
eq(chips.map((chip) => chip.textContent).join("|"), shown);
eq(chips.map((chip) => chip.className).join("|"), "limit|limit high|limit");
const reviewbox = {
  label: "reviewbox (PR reviews)", kind: "host", week_pct: null, resets: null, machines: [],
  chip: "reviewbox limit reached", status: "Claude weekly limits on reviewbox used up",
};
state.subscriptions = { items: [claude, { ...reviewbox, limit_reached: false }], days: [], tokens: [] };
renderLimits();
eq(document.getElementById("limits").children.map((chip) => chip.textContent).join("|"), "Claude A 68% · Wed 02:00");
state.subscriptions = { items: [claude, { ...reviewbox, limit_reached: true }], days: [], tokens: [] };
renderLimits();
const reached = document.getElementById("limits").children;
eq(reached.map((chip) => chip.textContent).join("|"), "Claude A 68% · Wed 02:00|reviewbox limit reached");
eq(reached[1].title, "Claude weekly limits on reviewbox used up");
eq(formatTokens(null), "unknown");
eq(formatTokens(1_480_000_000), "1.48B");
eq(formatTokens(2_500_000), "2.5M");
eq(formatTokens(48_200), "48k");
eq(formatTokens(0), "0");
const cell = tokenCell({ total: 1_200_000_000, out: 4_100_000, parts: { input: 1500, "cache read": 1_190_000_000 } });
eq(cell.textContent, "1.20B · out 4.1M");
eq(cell.title, "input 1,500\\ncache read 1,190,000,000");
eq(tokenCell(null).textContent, "unknown");
console.log("checks done");
"""


def run_page_script(tmp_path: Path, before: str, checks: str) -> str:
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + before + script.group(1) + checks)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_script_hides_the_sections_of_other_pages_and_marks_the_current_link(tmp_path: Path) -> None:
    run_page_script(tmp_path, ON_SPEND_PAGE, PAGE_CHECKS)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_limit_chips_say_the_percent_and_reset_or_unknown_and_turn_amber_from_80(tmp_path: Path) -> None:
    before = "\n".join(
        [
            'document.body = { dataset: { page: "spend" } };',
            'const limitsBox = new Node("span");',
            "const pageById = document.getElementById;",
            'document.getElementById = (id) => (id === "limits" ? limitsBox : pageById(id));',
        ]
    )
    assert "checks done" in run_page_script(tmp_path, before, CHIP_CHECKS)


def test_a_questions_or_answers_side_with_nothing_to_show_gives_the_other_the_full_row() -> None:
    html = PAGE.read_text()

    assert (
        "#top-pair > #needs:has(+ #answers[hidden]), #top-pair > #needs[hidden] + #answers { grid-column: 1 / -1; }"
        in html
    )


def test_the_spend_block_prints_no_account_lines_only_each_leads_share() -> None:
    html = PAGE.read_text()
    start = html.index("function renderSpend()")
    spend_script = html[start : html.index("const WEEKDAY_NAMES")]

    assert "spend.accounts" not in spend_script and "not active" not in spend_script
    assert "each lead's share of this week's tokens" in html
    assert 'if (spend.page) box.append(linkTo(spend.page, "Details"))' in spend_script


def test_the_asks_table_stacks_each_ask_under_560_px() -> None:
    html = PAGE.read_text()
    phone = html[html.index("@media (max-width: 560px)") :]

    assert ".asktable thead, .asktable .ask > tr.row > td.col-updated { display: none; }" in phone
    assert ".asktable .ask > tr.row { display: flex; flex-wrap: wrap;" in phone
