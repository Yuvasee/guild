import base64
import http.client
import threading
from collections.abc import Generator
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import BridgeEnv

from bridge import page_download, pinpoint, serve
from bridge.config import load_config
from bridge.db import transaction
from bridge.doc_nav import DOC_STYLE_ID, build_doc_style, convert_doc_to_viewable, remove_injected_parts
from bridge.page_download import convert_page_to_download, convert_page_to_downloadable
from bridge.pages import add_page
from bridge.serve import DashboardHandler, DashboardState

PNG = b"\x89PNG\r\n\x1a\nimage"
PAGE = """<!doctype html><html><head><link rel="stylesheet" href="look.css" media="screen">
<link rel="icon" href="icon.png"><script src="https://cdn.example/mermaid.min.js"></script>
<script src="local-mermaid.js" defer></script></head><body>
<img src="shot.png" alt="Shot" srcset="shot.png 1x"><img src="gone.png"><img src="data:image/png;base64,AA==">
<a href="http://127.0.0.1:8765/p/other/">other page</a> <a href="/reviews/o/r/1/doc">doc</a>
<a href="notes.html">notes</a> <a href="#top">top</a> <a href="https://example.com/x">site</a>
<textarea><img src="shot.png"></textarea><script>var s = '<a href="/p/x">';</script>
</body></html>"""
FILES = {
    "shot.png": ("image/png", PNG),
    "look.css": ("text/css", b"body{color:red}"),
    "local-mermaid.js": ("text/javascript", b'window.mermaid={};var t="</script>";'),
}


def read_file(name: str) -> tuple[str, bytes] | None:
    return FILES.get(name)


def test_the_one_file_copy_carries_its_own_files_and_no_link_back_to_this_machine() -> None:
    copy = convert_page_to_download(PAGE.encode(), read_file).decode()

    assert '<style media="screen">body{color:red}</style>' in copy and "look.css" not in copy
    assert '<img src="data:image/png;base64,iVBORw0KGgppbWFnZQ==" alt="Shot">' in copy, "srcset would load the file"
    script = base64.b64encode(FILES["local-mermaid.js"][1]).decode()
    assert f'<script src="data:text/javascript;base64,{script}" defer></script>' in copy, "defer keeps its timing"
    assert '<img><img src="data:image/png;base64,AA==">' in copy, "a file the folder lacks is dead in the copy too"
    for kept in ('src="https://cdn.example/mermaid.min.js"', 'href="#top"', 'href="https://example.com/x"'):
        assert kept in copy, kept
    for gone in ("127.0.0.1", 'href="/reviews', 'href="notes.html"', 'href="icon.png"'):
        assert gone not in copy, gone
    assert "<a>other page</a> <a>doc</a>\n<a>notes</a>" in copy, "the words stay, as plain text"
    assert '<textarea><img src="shot.png"></textarea>' in copy and "var s = '<a href=\"/p/x\">'" in copy


CDN = "https://cdn.jsdelivr.net/npm/mermaid"
MERMAID_PAGE = f"""<body><pre class="mermaid">graph LR; A-->B</pre>
<script src="{CDN}@11/dist/mermaid.min.js" integrity="sha384-x" crossorigin="anonymous"></script>
<script type="module">
  // import mermaid from "{CDN}@9/dist/mermaid.esm.min.mjs"
  import mermaid from '{CDN}@10.9.1/dist/mermaid.esm.min.mjs';
  mermaid.initialize({{ startOnLoad: true }});
</script><pre>import mermaid from "{CDN}@10.9.1/dist/mermaid.esm.min.mjs";</pre></body>"""


def test_mermaid_from_the_cdn_is_written_in_so_diagrams_draw_offline() -> None:
    asked: list[str] = []

    def read_mermaid(version: str) -> bytes:
        asked.append(version)
        return f"window.mermaid={{v:'{version}'}};".encode()

    copy = convert_page_to_download(MERMAID_PAGE.encode(), read_file, read_mermaid).decode()

    def data(version: str) -> str:
        return "data:text/javascript;base64," + base64.b64encode(f"window.mermaid={{v:'{version}'}};".encode()).decode()

    assert asked == ["11", "10.9.1"]
    assert f'<script src="{data("11")}"></script>' in copy, "integrity and crossorigin would refuse a data URL"
    module = f'<script src="{data("10.9.1")}"></script><script type="module">\n'
    module += f'  // import mermaid from "{CDN}@9/dist/mermaid.esm.min.mjs"\n  const mermaid = window.mermaid;\n'
    assert module in copy, "the module build would load more files from the CDN; a comment stays a comment"
    assert f'<pre>import mermaid from "{CDN}@10.9.1/dist/mermaid.esm.min.mjs";</pre>' in copy, "text is left alone"


def test_mermaid_stays_a_cdn_link_when_it_cannot_be_had() -> None:
    def read_nothing(_: str) -> None:
        return None

    assert convert_page_to_download(MERMAID_PAGE.encode(), read_file, read_nothing) == MERMAID_PAGE.encode()


def test_a_page_that_is_not_utf8_or_has_nothing_to_change_comes_back_as_it_was() -> None:
    latin = '<body><a href="/p/x">caf\xe9</a></body>'.encode("latin-1")
    assert convert_page_to_download(latin, read_file) == latin
    plain = b'<body><p>No links</p><a href="https://example.com">x</a></body>'
    assert convert_page_to_download(plain, read_file) == plain


def test_the_download_line_goes_before_the_shared_style_and_a_saved_copy_loses_it() -> None:
    styled = b"<body>" + build_doc_style().encode() + b"<p>x</p></body>"
    served = convert_page_to_downloadable(styled, "/p/plan/download")
    line = b'<script data-bridge-added="download">window.bridgeDownload="/p/plan/download";</script>'
    assert served == b"<body>" + line + styled[len(b"<body>") :]
    unstyled = b"<body><p>no style</p></body>"
    assert convert_page_to_downloadable(unstyled, "/p/plan/download") == unstyled
    assert remove_injected_parts(served.decode())[0] == "<body><p>x</p></body>"


class Server:
    def __init__(self, port: int) -> None:
        self.port = port

    def get(self, path: str) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result


@pytest.fixture
def server(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Generator[Server]:
    for key, value in bridge_env.env.items():
        monkeypatch.setenv(key, value)
    bundle = tmp_path / "pinpoint.iife.js"
    bundle.write_text("var Pinpoint = {};")
    monkeypatch.setattr(pinpoint, "bundle_file", lambda: bundle)
    monkeypatch.setattr(serve, "bundle_file", lambda: bundle)
    state = DashboardState(replace(load_config(), assistant_handle="b"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), type("TestHandler", (DashboardHandler,), {"state": state}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield Server(int(httpd.server_address[1]))
    httpd.shutdown()
    httpd.server_close()


def assert_one_file(body: bytes) -> None:
    for internal in (b"127.0.0.1", b"/api/", b"pinpoint", b'data-bridge-added="times"', b"window.bridgeDownload="):
        assert internal not in body, internal
    assert f'<style id="{DOC_STYLE_ID}"'.encode() in body and b'<script data-bridge-added="zoom">' in body
    assert b'src="data:image/png;base64,' in body


def test_a_page_downloads_as_one_file_and_only_the_served_page_links_to_it(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    source = tmp_path / "plan"
    source.mkdir()
    (source / "index.html").write_text(
        '<html><body><h1>Plan</h1><img src="img/shot.png"><a href="http://127.0.0.1:8765/p/x/">x</a>'
        '<pre class="mermaid">graph LR; A-->B</pre><script src="mermaid.min.js"></script></body></html>'
    )
    (source / "img").mkdir()
    (source / "img" / "shot.png").write_bytes(PNG)
    (source / "mermaid.min.js").write_text("window.mermaid={run:function(){}};")
    with transaction(conn := bridge_env.connect()):
        add_page(conn, "plan", "Plan", str(source), None, False, "a", 1000)

    (Path(bridge_env.env["BRIDGE_STATE_DIR"]) / "theme").write_text("dark\n")
    status, headers, body = server.get("/p/plan/download")
    assert (status, headers["Content-Disposition"]) == (200, 'attachment; filename="plan.html"')
    assert_one_file(body)
    assert b'window.bridgeTheme="dark"' in body, "the copy opens in the theme the reader chose"
    mermaid = base64.b64encode(b"window.mermaid={run:function(){}};")
    assert b'<script src="data:text/javascript;base64,' + mermaid + b'">' in body, "a mermaid kept beside the page"

    served = server.get("/p/plan/")[2]
    assert served.count(b'window.bridgeDownload="/p/plan/download"') == 1 and b"pinpoint" in served
    assert server.get("/p/nope/download")[0] == 404


def test_a_review_doc_downloads_as_one_file_without_the_behind_line(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = (
        b'<html><body><h2>A</h2><img src="shot.png"><h2>B</h2><a href="/reviews/Org/app/6/doc">6</a>'
        b'<img src="%2Fetc%2Fshot.png"></body></html>'
    )
    asked: list[str] = []

    def read_doc(_: object, repo: str, number: int) -> bytes | None:
        return doc if (repo, number) == ("Org/app", 7) else None

    def read_image(_: object, repo: str, number: int, name: str) -> tuple[str, bytes] | None:
        asked.append(name)
        return ("image/png", PNG) if (repo, number) == ("Org/app", 7) else None

    def serve_doc(*_: object) -> bytes:
        return b'<div data-bridge-added="behind">Behind the PR</div>' + convert_doc_to_viewable(doc)

    monkeypatch.setattr(serve, "read_registered_doc", read_doc)
    monkeypatch.setattr(serve, "read_doc_image", read_image)
    monkeypatch.setattr(serve, "map_doc_to_served", serve_doc)

    status, headers, body = server.get("/reviews/Org/app/7/doc/download")
    assert (status, headers["Content-Disposition"]) == (200, 'attachment; filename="Org-app-7.html"')
    assert_one_file(body)
    assert asked == ["shot.png"], "a path is never read, only a name beside the doc"
    assert b"Behind the PR" not in body and b'id="bridge-doc-nav"' in body and b"<a>6</a>" in body

    status, headers, served = server.get("/reviews/Org/app/7/doc")
    assert headers["Content-Security-Policy"] == "sandbox allow-scripts allow-downloads", "else the link does nothing"
    assert served.count(b'window.bridgeDownload="/reviews/Org/app/7/doc/download"') == 1
    assert b"window.bridgeStar=" not in served, "only a page in Pinned has a star"
    assert server.get("/reviews/Org/app/8/doc/download")[0] == 404


class CutResponse:
    def __init__(self, body: bytes, length: str) -> None:
        self.body, self.headers = body, {"Content-Length": length}

    def __enter__(self) -> "CutResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self, _: int) -> bytes:
        return self.body


def test_a_mermaid_build_cut_short_is_neither_used_nor_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [CutResponse(b"window.mermaid = ", "1000"), CutResponse(b"window.mermaid={};", "18")]

    def open_url(*_: object, **__: object) -> CutResponse:
        return responses.pop(0)

    monkeypatch.setattr(page_download.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(page_download, "_mermaid_builds", {})
    assert page_download.fetch_mermaid("11") is None
    assert page_download.fetch_mermaid("11") == b"window.mermaid={};"
    assert page_download.fetch_mermaid("11") == b"window.mermaid={};" and not responses, "kept, not fetched again"
