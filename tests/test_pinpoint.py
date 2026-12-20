import http.client
import json
import re
import shutil
import subprocess
import threading
from collections.abc import Generator
from dataclasses import dataclass, replace
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import BridgeEnv, SpawnProcess
from test_feed import start
from test_reviews import CONFIG, make_pr
from test_sandbox_card import COMMENT

from bridge import pinpoint, sandbox_card, serve
from bridge.config import load_config, state_dir
from bridge.db import transaction
from bridge.doc_nav import build_doc_style, remove_injected_parts
from bridge.pages import add_page
from bridge.pinpoint import (
    MAX_PINPOINT_BYTES,
    PinpointError,
    build_doc_key,
    convert_doc_to_pinpointed,
    find_delivery,
    map_form_to_report,
    write_report_folder,
)
from bridge.reviews import store_open_prs
from bridge.serve import DashboardHandler, DashboardState

WEB = Path(__file__).parent.parent / "src/bridge/web"
BOUNDARY = "----formBoundaryX7"
# Bytes a careless parser would mangle: CR, LF, CRLF, a fake boundary line and every byte value.
IMAGE = bytes(range(256)) * 4 + b"\r\n--" + BOUNDARY.encode() + b"x\r\n\n\r" + b"\x00" * 7


def build_form(report: dict[str, object], files: list[tuple[str, bytes]]) -> bytes:
    parts = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="report"\r\n\r\n'.encode() + json.dumps(report).encode()
    ]
    for name, data in files:
        head = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
        parts.append((head + "Content-Type: image/webp\r\n\r\n").encode() + data)
    return b"\r\n".join(parts) + f"\r\n--{BOUNDARY}--\r\n".encode()


CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
DOC = b"<html><body><h1>Doc</h1></body></html>"
DOC_WITH_IMAGES = (
    b'<body><img alt="a src=\'x.png\'" src="shot.png"><textarea><img src="t.png"></textarea><img src="/a.png">'
)


def serve_doc(*_: object) -> bytes:
    return DOC


def read_comment(*_: object) -> str:
    return COMMENT


def report(url: str, note: str = "The Send button hides the last line") -> dict[str, object]:
    return {"version": 1, "note": note, "createdAt": "2026-11-27T14:30:05.123Z", "page": {"url": url}}


def test_a_report_and_its_images_land_in_a_folder_byte_for_byte(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    sent = report("http://127.0.0.1:8765/", note="Ünïcode: the save button is cut off!")
    sent["selection"] = {"text": "Weekly   totals\nby team", "heading": "Totals"}
    parsed, found = map_form_to_report(
        build_form(sent, [("screenshot.webp", IMAGE), ("shape-1.webp", b"crop")]), CONTENT_TYPE
    )

    folder = write_report_folder(parsed, found, 1_764_253_805)
    again = write_report_folder(parsed, found, 1_764_253_805)

    assert folder.parent == bridge_env.state_dir / "pinpoint"
    assert folder.name == "20251127-143005-ünïcode-the-save-button-is-cut-off"
    assert again.name == folder.name + "-2"
    assert (folder / "screenshot.webp").read_bytes() == IMAGE
    assert (folder / "shape-1.webp").read_bytes() == b"crop"
    assert json.loads((folder / "report.json").read_text()) == sent
    note = (folder / "note.md").read_text()
    assert "Ünïcode: the save button is cut off!" in note
    assert '- Selected text: "Weekly totals by team"' in note
    assert "- Files: screenshot.webp, shape-1.webp" in note


def test_half_an_emoji_from_the_librarys_cut_text_is_saved_and_sent(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(bridge_env.state_dir))
    # What JSON.stringify writes for a string cut inside an emoji: a lone high surrogate, escaped.
    form = build_form({}, []).replace(b"{}", b'{"note": "cut \\ud83d", "shapes": [{"text": "a\\ud83d"}]}')
    parsed, found = map_form_to_report(form, CONTENT_TYPE)
    folder = write_report_folder(parsed, found, 1_764_253_805)
    assert json.loads((folder / "report.json").read_text())["shapes"] == [{"text": "a?"}]
    assert "cut ?" in (folder / "note.md").read_text()


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ([("../escape.webp", b"x")], "bad file name"),
        ([(".hidden", b"x")], "bad file name"),
        ([("report.json", b"x")], "bad file name"),
        ([("a.webp", b"x"), ("a.webp", b"y")], "bad file name"),
        ([("REPORT.JSON", b"x")], "bad file name"),
        ([("a.webp", b"x"), ("A.webp", b"y")], "bad file name"),
        ([(f"f{n}.webp", b"") for n in range(51)], "more than 50 files"),
    ],
)
def test_a_file_name_that_could_leave_the_folder_or_overwrite_the_report_is_refused(
    files: list[tuple[str, bytes]], why: str
) -> None:
    with pytest.raises(PinpointError, match=why):
        map_form_to_report(build_form(report("/"), files), CONTENT_TYPE)


def test_a_form_without_a_report_or_a_note_is_refused() -> None:
    with pytest.raises(PinpointError, match="missing report"):
        map_form_to_report(b"--x--\r\n", "multipart/form-data; boundary=x")
    with pytest.raises(PinpointError, match="no note"):
        map_form_to_report(build_form({"page": {}}, []), CONTENT_TYPE)
    with pytest.raises(PinpointError, match="multipart"):
        map_form_to_report(b"{}", "application/json")


@dataclass
class Server:
    base: str
    port: int
    state: DashboardState

    @property
    def page(self) -> dict[str, str]:
        """What a browser sends with a post from one of bridge's own pages."""
        return {"Origin": self.base, "Sec-Fetch-Site": "same-origin", "Content-Type": CONTENT_TYPE}

    def request(
        self, method: str, body: bytes = b"", headers: dict[str, str] | None = None, path: str = "/api/pinpoint"
    ) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers={"Host": f"127.0.0.1:{self.port}", **(headers or {})})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read().decode()
        conn.close()
        return result


@pytest.fixture
def installed_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bundle = tmp_path / "pinpoint.iife.js"
    bundle.write_text("var Pinpoint = {};")
    monkeypatch.setattr(pinpoint, "bundle_file", lambda: bundle)
    monkeypatch.setattr(serve, "bundle_file", lambda: bundle)
    return bundle


@pytest.fixture
def server(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch) -> Generator[Server]:
    for key, value in bridge_env.env.items():
        monkeypatch.setenv(key, value)
    state = DashboardState(replace(load_config(), assistant_handle="b"))
    handler = type("TestHandler", (DashboardHandler,), {"state": state})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = int(httpd.server_address[1])
    yield Server(f"http://127.0.0.1:{port}", port, state)
    httpd.shutdown()
    httpd.server_close()


def test_only_a_post_from_bridges_own_pages_is_taken(server: Server) -> None:
    form = build_form(report(f"{server.base}/"), [("screenshot.webp", IMAGE)])
    for change in (
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": ""},
        {"Origin": ""},
        {"Host": "evil.example"},
    ):
        headers = {k: v for k, v in {**server.page, **change}.items() if v}
        assert server.request("POST", form, headers)[0] == 403, change
    status, _, detail = server.request("POST", form, server.page)
    assert status == 409 and "saved in" in detail, "nobody is live to take it, but the report is kept"
    assert server.request("OPTIONS", headers={"Origin": "null"})[0] == 403, "only a review doc's address is preflighted"


def test_a_report_over_the_cap_is_refused_before_it_is_read(server: Server) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.putrequest("POST", "/api/pinpoint", skip_host=True)
    for name, value in {
        "Host": f"127.0.0.1:{server.port}",
        **server.page,
        "Content-Length": str(MAX_PINPOINT_BYTES + 1),
    }.items():
        conn.putheader(name, value)
    conn.endheaders()
    response = conn.getresponse()
    assert response.status == 413
    assert "the most is 26,214,400" in response.read().decode()
    conn.close()
    general_cap = serve.MAX_POST_BYTES
    form = build_form(report(f"{server.base}/"), [("screenshot.webp", IMAGE * ((general_cap // len(IMAGE)) + 2))])
    status, _, detail = server.request("POST", form, server.page)
    assert len(form) > general_cap and status in (200, 409), detail


def last_message(bridge_env: BridgeEnv) -> tuple[str, list[str]]:
    conn = bridge_env.connect()
    row = conn.execute("SELECT id, body FROM messages ORDER BY id DESC LIMIT 1").fetchone()
    to = [r["handle"] for r in conn.execute("SELECT handle FROM message_recipients WHERE message_id = ?", (row["id"],))]
    return str(row["body"]), [h for h in to if h != "user"]


def test_each_page_reports_to_its_owner_and_a_gone_or_remote_owner_falls_back_to_the_assistant(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, server: Server
) -> None:
    start(bridge_env, spawn_process, agterm_tabs=False)
    source = bridge_env.root / "pages"
    source.mkdir()
    (source / "index.html").write_text("<h1>Plan</h1>")
    conn = bridge_env.connect()
    with transaction(conn):
        add_page(conn, "weekly-plan", "Weekly plan", str(source), None, False, "a", 1000)
        add_page(conn, "old-notes", "Old notes", str(source), None, False, "gone-worker", 1000)

    def send(path: str, note: str) -> tuple[str, list[str]]:
        form = build_form(report(server.base + path, note=note), [("screenshot.webp", b"img")])
        status, _, detail = server.request("POST", form, server.page)
        assert status == 200, (path, detail)
        return last_message(bridge_env)

    cases = [
        ("/", "b", "the dashboard"),
        ("/guild", "b", "the dashboard"),
        ("/p/weekly-plan/", "a", "page weekly-plan"),
        ("/p/weekly-plan/charts.html", "a", "page weekly-plan"),
        ("/p/old-notes/", "b", "page old-notes"),
        ("/p/no-such-page/", "b", "a page bridge does not know"),
        ("/reviews/Org/app/7/doc", "b", "a page bridge does not know"),
    ]
    for n, (path, to, where) in enumerate(cases):
        body, recipients = send(path, f"Spot {n}")
        assert recipients == [to], path
        assert body.startswith(f"Pinpoint on {where}: Spot {n}\nReport: {bridge_env.state_dir}/pinpoint/"), body
        folder = Path(body.split("Report: ", 1)[1].split("/ (", 1)[0])
        assert (folder / "screenshot.webp").read_bytes() == b"img"
    sender = bridge_env.connect().execute("SELECT from_handle FROM messages ORDER BY id DESC LIMIT 1").fetchone()
    assert sender["from_handle"] == "user"

    with transaction(conn):
        conn.execute(
            "UPDATE instances SET kind = 'host:devbox' WHERE ended_at IS NULL AND surface = "
            "(SELECT surface FROM surfaces WHERE handle = 'a')"
        )
    assert send("/p/weekly-plan/", "Spot on a host")[1] == ["b"], "a worker on a host cannot open the folder here"
    with transaction(conn):
        surface = conn.execute("SELECT surface FROM surfaces WHERE handle = 'a'").fetchone()["surface"]
        conn.execute("UPDATE surfaces SET handle = 'renamed-a' WHERE handle = 'a'")
        conn.execute("INSERT INTO handle_aliases (handle, surface, retired_at) VALUES ('a', ?, 0)", (surface,))
    assert send("/p/weekly-plan/", "Spot after a rename")[1] == ["b"], "the page still names its old handle"

    body, recipients = send("/", "The link /p/no-such-page is broken")
    assert recipients == ["b"]
    assert "The link (page no-such-page, no local file) is broken" in body, "a quoted dead link must not block it"


def test_find_delivery_reads_only_the_path_of_the_page_url(bridge_env: BridgeEnv) -> None:
    conn = bridge_env.connect()
    assert find_delivery(conn, CONFIG, {"note": "x"}).handles == (CONFIG.assistant_handle,)
    assert find_delivery(conn, CONFIG, {"note": "x", "page": "not a dict"}).where == "the dashboard"


def test_the_widget_is_on_the_dashboard_pages_and_review_docs_only_when_the_bundle_is_installed(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "plan"
    source.mkdir()
    (source / "index.html").write_text("<html><body><h1>Plan</h1></body></html>")
    conn = bridge_env.connect()
    with transaction(conn):
        add_page(conn, "plan", "Plan", str(source), None, False, "a", 1000)
    monkeypatch.setattr(serve, "map_doc_to_served", serve_doc)
    tag = '<script data-bridge-added="pinpoint" src="/pinpoint.js"></script>'

    def surfaces() -> list[str]:
        return [
            server.request("GET", path="/")[2],
            server.request("GET", path="/p/plan/")[2],
            server.request("GET", path="/p/plan/index.html")[2],
        ]

    assert not any('data-bridge-added="pinpoint"' in page for page in surfaces())
    assert "pinpoint" not in server.request("GET", path="/reviews/Org/app/7/doc")[2]
    assert server.request("GET", path="/pinpoint/lib.js")[0] == 404

    bundle = tmp_path / "pinpoint.iife.js"
    bundle.write_text("var Pinpoint = {};")
    monkeypatch.setattr(pinpoint, "bundle_file", lambda: bundle)
    monkeypatch.setattr(serve, "bundle_file", lambda: bundle)
    for page in surfaces():
        assert page.count(tag) == 1 and page.index(tag) < page.rindex("</body>"), page[-300:]
    key = build_doc_key(server.state.pinpoint_secret, "org/APP", 7)
    doc_tag = f'<script data-bridge-added="pinpoint" src="/pinpoint.js" data-key="{key}"'
    doc_tag += ' data-url="/api/pinpoint?doc=Org/app/7"></script></body>'
    assert doc_tag in server.request("GET", path="/reviews/Org/app/7/doc")[2]
    assert server.request("GET", path="/pinpoint/lib.js")[2] == "var Pinpoint = {};"
    assert "Pinpoint.createPinpoint" in server.request("GET", path="/pinpoint.js")[2]


@pytest.mark.parametrize("with_bundle", [False, True])
def test_every_page_and_review_doc_gets_the_diagram_zoom_and_the_dashboard_does_not(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, with_bundle: bool
) -> None:
    source = tmp_path / "plan"
    source.mkdir()
    (source / "index.html").write_text("<html><body><h1>Plan</h1></body></html>")
    with transaction(conn := bridge_env.connect()):
        add_page(conn, "plan", "Plan", str(source), None, False, "a", 1000)
    if with_bundle:
        bundle = tmp_path / "pinpoint.iife.js"
        bundle.write_text("var Pinpoint = {};")
        monkeypatch.setattr(pinpoint, "bundle_file", lambda: bundle)
        monkeypatch.setattr(serve, "bundle_file", lambda: bundle)
    based = b'<html><head><base href="https://cdn.example/r/"></head><body><h1>Doc</h1></body></html>'

    def serve_based_doc(*_: object) -> bytes:
        return based

    monkeypatch.setattr(serve, "map_doc_to_served", serve_based_doc)
    zoom = '<script data-bridge-added="zoom">'
    assert zoom not in server.request("GET", path="/")[2]
    for path in ("/p/plan/", "/p/plan/index.html", "/reviews/Org/app/7/doc"):
        page = server.request("GET", path=path)[2]
        assert page.count(zoom) == 1 and page.index(zoom) < page.rindex("</body>"), path
    assert "pinpoint" not in server.request("GET", path="/reviews/Org/app/7/doc")[2], "a <base> doc gets no pinpoint"


def test_a_review_doc_with_the_doc_style_gets_the_widget(
    server: Server, installed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    style = build_doc_style()
    assert "<base>" in style, "the doc style mentions <base> in a script, as served docs carry it"
    styled = f"<html><head>{style}</head><body><h1>Doc</h1></body></html>".encode()

    def serve_styled_doc(*_: object) -> bytes:
        return styled

    monkeypatch.setattr(serve, "map_doc_to_served", serve_styled_doc)
    assert 'data-bridge-added="pinpoint"' in server.request("GET", path="/reviews/Org/app/7/doc")[2]


def test_a_sandbox_card_never_gets_the_widget(
    bridge_env: BridgeEnv, installed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = bridge_env.connect()
    with transaction(conn):
        store_open_prs(conn, [make_pr(title="Add export")], 500)
    for key, value in bridge_env.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sandbox_card, "fetch_sandbox_comment", read_comment)
    card = DashboardState(replace(CONFIG, sandbox_repos=("Org/app",))).read_sandbox_card("Org/app", 7)
    assert card is not None and "Add export" in card
    assert "pinpoint" not in card.lower()


PAUSE_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
(async () => {
  // The page's first refresh waits on a fetch that never answers here.
  refreshing = false;
  const LOAD = load;
  let loads = 0;
  load = async () => { loads += 1; };
  globalThis.bridgePinpointOpen = true;
  await refresh();
  eq(loads, 0);
  globalThis.bridgePinpointOpen = false;
  await refresh();
  eq(loads, 1);

  load = LOAD;
  let rendered = 0;
  RENDERERS.length = 0;
  RENDERERS.push(() => { rendered += 1; });
  let answer;
  globalThis.fetch = () => new Promise((resolve) => { answer = resolve; });
  const waiting = refresh();
  globalThis.bridgePinpointOpen = true;
  answer({ ok: true, json: async () => ({}) });
  await waiting;
  eq(rendered, 0);

  // An armed button's timeout and the clock tick draw outside refresh.
  let alive = 0;
  setAlive = () => { alive += 1; };
  const STATE = state;
  state = null;
  renderVerdict();
  renderQueue();
  eq(alive, 0);
  state = STATE;
  globalThis.bridgePinpointOpen = false;
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""

LOADER_CHECKS = """
const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
const added = [];
let options = null;
globalThis.window = globalThis;
globalThis.document = {
  head: { appendChild: (node) => added.push(node) },
  createElement: (tag) => ({ tag }),
};
eval(SCRIPT);
eval(SCRIPT);
eq(added.length, 2);
eq(added[1].src, "/pinpoint/lib.js");
window.Pinpoint = {
  httpTransport: (o) => ({ transport: o }),
  createPinpoint: (o) => { options = o; return { isOpen: false }; },
};
added[1].onload();
eq(options.capture, "dom");
eq(options.button, true);
eq(options.transport.transport.url, "/api/pinpoint");
options.host.onOpen();
eq(window.bridgePinpointOpen, true);
options.host.onClose();
eq(window.bridgePinpointOpen, false);

// A review doc's tag names its own address and key, and the loader puts the key on the server's own images.
delete window.bridgePinpoint;
const own = "http://127.0.0.1:8765/reviews/Org/app/7/";
globalThis.location = { origin: "http://127.0.0.1:8765", href: own + "doc" };
const images = [
  { src: own + "shot.png" },
  { src: "https://cdn.example/a.png" },
  { src: own + "b.png?v=2" },
  { src: "data:image/png;base64,AAAA" },
  { src: "" },
  { src: "http://[bad" },
  { src: own + "old.png?k=stale" },
];
document.images = images;
document.currentScript = { dataset: { url: "/api/pinpoint?doc=Org/app/7", key: "k7" } };
eval(SCRIPT);
eq(images[0].src, own + "shot.png?k=k7");
eq(images[1].src, "https://cdn.example/a.png");
eq(images[2].src, own + "b.png?v=2");
eq(images[3].src, "data:image/png;base64,AAAA");
eq(images[4].src, "");
eq(images[5].src, "http://[bad");
eq(images[6].src, own + "old.png?k=k7");
added[3].onload();
eq(options.transport.transport.url, "/api/pinpoint?doc=Org/app/7");
eq(options.transport.transport.key, "k7");
images.push({ src: own + "late.png" });
options.host.onOpen();
eq(images[7].src, own + "late.png?k=k7");
eq(images[0].src, own + "shot.png?k=k7");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_dashboard_holds_its_refresh_while_pinpoint_is_open(tmp_path: Path) -> None:
    from test_page_input_errors import DOM

    script = re.search(r"<script>(.*)</script>", (WEB / "guild.html").read_text(), re.S)
    assert script is not None
    path = tmp_path / "guild.js"
    path.write_text(DOM + script.group(1) + PAUSE_CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_loader_loads_the_bundle_once_and_sets_the_snapshot_and_the_pause(tmp_path: Path) -> None:
    path = tmp_path / "loader.js"
    path.write_text(f"const SCRIPT = {json.dumps((WEB / 'pinpoint.js').read_text())};\n" + LOADER_CHECKS)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr


def doc_headers(server: Server, key: str) -> dict[str, str]:
    """What a browser sends with a post from a review doc: its origin is opaque, so "null"."""
    return {"Origin": "null", "Sec-Fetch-Site": "cross-site", "Content-Type": CONTENT_TYPE, "X-Pinpoint-Key": key}


def test_a_review_doc_posts_only_to_its_own_address_with_its_own_key(server: Server) -> None:
    key = build_doc_key(server.state.pinpoint_secret, "Org/app", 7)
    other = build_doc_key(server.state.pinpoint_secret, "Org/app", 8)
    form = build_form(report(f"{server.base}/reviews/Org/app/7/doc"), [("screenshot.webp", IMAGE)])
    doc = "/api/pinpoint?doc=Org/app/7"
    for path, headers in (
        (doc, {**doc_headers(server, other)}),
        (doc, {**doc_headers(server, "é")}),
        (doc, {k: v for k, v in doc_headers(server, key).items() if k != "X-Pinpoint-Key"}),
        (doc, {**doc_headers(server, key), "Origin": "https://evil.example"}),
        (doc, {**doc_headers(server, key), "Host": "evil.example"}),
        (doc, {**server.page}),
        (doc, {**server.page, "X-Pinpoint-Key": key}),
        ("/api/pinpoint", doc_headers(server, key)),
    ):
        status, response, _ = server.request("POST", form, headers, path)
        assert status == 403, (path, headers)
    assert "reload the doc" in server.request("POST", form, doc_headers(server, other), doc)[2], (
        "a key from before a restart"
    )
    status, response, detail = server.request("POST", form, doc_headers(server, key), doc)
    assert status == 409 and "saved in" in detail, "nobody is live to take it, but the report is kept"
    assert response["Access-Control-Allow-Origin"] == "null", "the doc's page may read the answer"

    preflight = {"Origin": "null", "Access-Control-Request-Headers": "x-pinpoint-key"}
    status, response, _ = server.request("OPTIONS", headers=preflight, path=doc)
    assert status == 204
    assert response["Access-Control-Allow-Origin"] == "null"
    assert response["Access-Control-Allow-Headers"] == "X-Pinpoint-Key"
    assert server.request("OPTIONS", headers={**preflight, "Origin": "https://evil.example"}, path=doc)[0] == 403
    assert server.request("OPTIONS", headers={**preflight, "Host": "evil.example"}, path=doc)[0] == 403


def test_a_review_docs_snapshot_reads_only_its_own_images_and_only_with_its_key(
    server: Server, installed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    images = {("Org/app", 7, "shot.png"): b"seven", ("Org/app", 8, "shot.png"): b"eight"}

    def read_image(_: object, repo: str, number: int, name: str) -> tuple[str, bytes] | None:
        found = images.get((repo, number, name))
        return None if found is None else ("image/png", found)

    def serve_doc_with_images(*_: object) -> bytes:
        return DOC_WITH_IMAGES

    monkeypatch.setattr(serve, "map_doc_to_served", serve_doc_with_images)
    monkeypatch.setattr(serve, "read_doc_image", read_image)
    key = build_doc_key(server.state.pinpoint_secret, "Org/app", 7)

    page = server.request("GET", path="/reviews/Org/app/7/doc")[2]
    assert page.startswith(DOC_WITH_IMAGES.decode()), "the server leaves the doc's own HTML as it is"

    status, response, body = server.request(
        "GET", headers={"Origin": "null"}, path=f"/reviews/Org/app/7/shot.png?k={key}"
    )
    assert (status, body, response["Access-Control-Allow-Origin"]) == (200, "seven", "null")
    for path in ("/reviews/Org/app/7/shot.png", f"/reviews/Org/app/8/shot.png?k={key}"):
        status, response, _ = server.request("GET", headers={"Origin": "null"}, path=path)
        assert "Access-Control-Allow-Origin" not in response and status != 200, path
    status, response, body = server.request("GET", path=f"/reviews/Org/app/7/shot.png?k={key}")
    assert (status, body) == (200, "seven") and "Access-Control-Allow-Origin" not in response, "the doc's own <img>"


def test_a_review_docs_report_goes_to_its_prs_owner_and_a_remote_or_missing_owner_to_the_assistant(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess, server: Server
) -> None:
    start(bridge_env, spawn_process, agterm_tabs=False)
    conn = bridge_env.connect()
    with transaction(conn):
        conn.execute(
            "INSERT INTO claims (resource, token, holder_conversation, holder_handle, acquired_at, renewed_at,"
            " expires_at) VALUES ('pr:org/app#7', 't', 'conv-a', 'a', 1, 2, 9999999999999)"
        )
    key = build_doc_key(server.state.pinpoint_secret, "Org/app", 7)

    def send(note: str) -> tuple[str, list[str]]:
        form = build_form(report(f"{server.base}/reviews/Org/app/7/doc", note=note), [("screenshot.webp", b"img")])
        status, _, detail = server.request("POST", form, doc_headers(server, key), "/api/pinpoint?doc=Org/app/7")
        assert status == 200, detail
        return last_message(bridge_env)

    body, recipients = send("This step is wrong")
    assert recipients == ["a"]
    assert body.startswith("Pinpoint on the review doc /reviews/Org/app/7/doc: This step is wrong\nReport: "), body
    sender = conn.execute("SELECT from_handle FROM messages ORDER BY id DESC LIMIT 1").fetchone()
    assert sender["from_handle"] == "user"
    with transaction(conn):
        conn.execute(
            "UPDATE instances SET kind = 'host:devbox' WHERE ended_at IS NULL AND surface = "
            "(SELECT surface FROM surfaces WHERE handle = 'a')"
        )
    assert send("On a host")[1] == ["b"], "a worker on a host cannot open the folder here"
    with transaction(conn):
        conn.execute("DELETE FROM claims")
    assert send("Nobody owns it")[1] == ["b"]


def test_a_served_doc_keeps_its_html_and_a_doc_with_a_base_gets_no_pinpoint(installed_bundle: Path) -> None:
    served = convert_doc_to_pinpointed(DOC_WITH_IMAGES, "Org/app", 7, "a" * 64)
    assert served.startswith(DOC_WITH_IMAGES) and b"pinpoint" in served[len(DOC_WITH_IMAGES) :]
    assert remove_injected_parts(served.decode())[0] == DOC_WITH_IMAGES.decode(), "a saved copy is the doc again"
    based = b'<html><head><base href="https://cdn.example/r/"></head><body><img src="shot.png"></body></html>'
    assert convert_doc_to_pinpointed(based, "Org/app", 7, "a" * 64) == based, (
        "its loader and key would go to cdn.example"
    )


def test_a_doc_key_survives_a_server_restart() -> None:
    secret = serve.read_pinpoint_secret()
    assert serve.read_pinpoint_secret() == secret, "a restart reads the same secret, so a doc's key still matches"
    saved = state_dir() / serve.PINPOINT_SECRET_FILE
    assert saved.stat().st_mode & 0o777 == 0o600
