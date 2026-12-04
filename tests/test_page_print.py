import shutil
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

import pytest
from test_page_check import browser  # pyright: ignore[reportUnusedImport]  # noqa: F401

from bridge.doc_nav import build_doc_style, convert_page_to_zoomable, convert_served_page_to_styled

WEB = files("bridge").joinpath("web")

# The library is not in a checkout: its host element, styled inline as the library styles it.
LIBRARY = """window.Pinpoint = {httpTransport() {}, createPinpoint() {
  const host = document.createElement("pinpoint-widget");
  host.style.cssText = "position:fixed;right:20px;bottom:20px;display:block";
  host.textContent = "PINPOINTBUTTON";
  document.documentElement.append(host);
}};"""

# Names every injected button in words a PDF keeps, and shows the zoom button as a pointer over the diagram would.
NAME_BUTTONS = """<script>setTimeout(() => {
  for (const button of document.querySelectorAll("#ds-theme button")) button.textContent = "THEMEBUTTON";
  for (const button of document.querySelectorAll(".bdz-btn")) {
    button.textContent = "ZOOMBUTTON";
    button.classList.add("bdz-show");
  }
}, 1000)</script>"""


def test_each_injected_button_has_a_print_rule() -> None:
    assert "@media print{pinpoint-widget{display:none!important}}" in WEB.joinpath("pinpoint.js").read_text()
    assert "@media print{.bdz-btn,.bdz-overlay{display:none}}" in WEB.joinpath("diagram-zoom.js").read_text()
    assert "@media print{#ds-theme{display:none}}" in build_doc_style()


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


def test_a_printed_page_shows_no_injected_button(browser: str, tmp_path: Path) -> None:  # noqa: F811
    pdftotext = shutil.which("pdftotext")
    if pdftotext is None:
        pytest.skip("no pdftotext on this host")
    body = b'<html><body><h1>PAGETEXT</h1><svg width="600" height="400"></svg></body></html>'
    served = convert_page_to_zoomable(convert_served_page_to_styled(body))
    served = served.replace(b"</body>", b'<script src="/pinpoint.js"></script>' + NAME_BUTTONS.encode() + b"</body>")
    (tmp_path / "index.html").write_bytes(served)
    (tmp_path / "pinpoint.js").write_text(WEB.joinpath("pinpoint.js").read_text())
    (tmp_path / "pinpoint").mkdir()
    (tmp_path / "pinpoint" / "lib.js").write_text(LIBRARY)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # To stdout: a snap Chromium has a /tmp of its own.
        printed = subprocess.run(
            [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--use-mock-keychain",
             "--password-store=basic", f"--user-data-dir={tmp_path / 'profile'}", "--virtual-time-budget=5000",
             "--print-to-pdf=/dev/stdout", f"http://127.0.0.1:{server.server_address[1]}/"],
            capture_output=True, timeout=60, check=True,
        ).stdout  # fmt: skip
    finally:
        server.shutdown()
        server.server_close()
    text = subprocess.run([pdftotext, "-", "-"], input=printed, capture_output=True, check=True).stdout.decode()

    assert "PAGETEXT" in text
    assert "BUTTON" not in text
