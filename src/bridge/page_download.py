import base64
import http.client
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from html.parser import HTMLParser

from bridge.doc_nav import ADDED, DOC_STYLE_ID, build_tag

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_INERT_TAGS = ("template", "textarea")
_LINK_ATTRIBUTE = {"a": "href", "area": "href", "link": "href"} | dict.fromkeys(
    ("img", "script", "iframe", "source", "video", "audio", "embed"), "src"
)

MERMAID_MAX_BYTES = 8_000_000
_MERMAID_SCRIPT = re.compile(r"https://cdn\.jsdelivr\.net/npm/mermaid@([\w.-]+)/dist/mermaid\.min\.js")
_MERMAID_IMPORT = re.compile(
    r"""(?m)^([ \t]*)import\s+mermaid\s+from\s*(["'])"""
    r"https://cdn\.jsdelivr\.net/npm/mermaid@([\w.-]+)/dist/mermaid\.esm\.min\.mjs\2[ \t]*;?"
)
_mermaid_builds: dict[str, bytes] = {}

ReadAsset = Callable[[str], tuple[str, bytes] | None]
"""A file the page names by a relative path: its content type and bytes; None when there is no such file."""
ReadMermaid = Callable[[str], bytes | None]
"""Mermaid's one-file build of a version; None when it cannot be had."""


def fetch_mermaid(version: str) -> bytes | None:
    """Mermaid's one-file build of the version a page loads, from the CDN the page names, kept for the process."""
    if version not in _mermaid_builds:
        url = f"https://cdn.jsdelivr.net/npm/mermaid@{version}/dist/mermaid.min.js"
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                build = response.read(MERMAID_MAX_BYTES + 1)
                promised = response.headers.get("Content-Length")
        except (OSError, ValueError, http.client.HTTPException):
            return None
        # A connection cut short can end the read early without an error; kept, that would break every later copy.
        if len(build) > MERMAID_MAX_BYTES or (promised is not None and promised != str(len(build))):
            return None
        _mermaid_builds[version] = build
    return _mermaid_builds[version]


def _build_data_url(kind: str, data: bytes) -> str:
    return f"data:{kind};base64,{base64.b64encode(data).decode()}"


def _is_local(url: str) -> bool:
    """A link that leads only to this machine or this server: dead in a file sent to someone else."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("", "http", "https"):
        return False
    if parts.netloc:
        return (parts.hostname or "") in LOCAL_HOSTS
    return not parts.scheme and not url.strip().startswith("#")


def _map_relative_url_to_name(url: str) -> str | None:
    """The file name a relative src or href points at, without its query; None for an absolute or empty one."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme or parts.netloc or not parts.path or parts.path.startswith("/"):
        return None
    return urllib.parse.unquote(parts.path)


class _DownloadScanner(HTMLParser):
    """Tags to change for a one-file copy, as a browser would parse them: never inside a script, a style, a comment,
    a textarea or a template. Each edit is (start, end, replacement)."""

    def __init__(self, text: str, read_asset: ReadAsset, read_mermaid: ReadMermaid) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.read_asset = read_asset
        self.read_mermaid = read_mermaid
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.edits: list[tuple[int, int, str]] = []
        self.inert = 0
        self._script: tuple[int, int] | None = None
        """An inline module script being read: where its start tag starts and ends."""

    def _read(self, url: str | None) -> tuple[str, bytes] | None:
        name = _map_relative_url_to_name(url or "")
        return None if name is None else self.read_asset(name)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, closed=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, closed=True)

    def handle_endtag(self, tag: str) -> None:
        if tag in _INERT_TAGS and self.inert:
            self.inert -= 1
        if tag == "script" and self._script is not None:
            at, end = self._script
            self._script = None
            line, column = self.getpos()
            close = self.line_starts[line - 1] + column
            found = _MERMAID_IMPORT.search(self.text, end, close)
            build = self.read_mermaid(found.group(3)) if found else None
            if found and build is not None:
                # The module build loads more files from the CDN; the one-file build sets the same object as a global.
                classic = f'<script src="{_build_data_url("text/javascript", build)}"></script>'
                self.edits.append((at, end, classic + self.text[at:end]))
                self.edits.append((found.start(), found.end(), f"{found.group(1)}const mermaid = window.mermaid;"))

    def _open(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> None:
        if tag in _INERT_TAGS and not closed:
            self.inert += 1
        if self.inert:
            return
        line, column = self.getpos()
        at = self.line_starts[line - 1] + column
        end = at + len(self.get_starttag_text() or "")
        named = dict(attrs)
        if tag == "script" and not closed and "src" not in named and (named.get("type") or "").lower() == "module":
            self._script = (at, end)
        piece = self._change(tag, attrs, named)
        if piece is not None:
            self.edits.append((at, end, piece))

    def _change(self, tag: str, attrs: list[tuple[str, str | None]], named: dict[str, str | None]) -> str | None:
        link = _LINK_ATTRIBUTE.get(tag)
        url = named.get(link) if link is not None else None
        if link is None or url is None:
            return None
        mermaid = _MERMAID_SCRIPT.fullmatch(url.strip()) if tag == "script" else None
        build = self.read_mermaid(mermaid.group(1)) if mermaid else None
        found = (
            ("text/javascript", build) if build is not None else self._read(url) if tag in ("img", "script") else None
        )
        if found is not None:
            # A data URL, not inline text: an inline script ignores defer and async, so it would run at another time.
            data = _build_data_url(*found)
            dropped = ("srcset", "integrity", "crossorigin")
            return build_tag(tag, [(k, data if k == "src" else v) for k, v in attrs if k not in dropped])
        stylesheet = "stylesheet" in (named.get("rel") or "").lower().split()
        if tag == "link" and stylesheet and (found := self._read(url)) is not None:
            css = found[1].decode("utf-8", "replace").replace("</style", "<\\/style")
            media = [("media", named["media"])] if named.get("media") else []
            return build_tag("style", media) + css + "</style>"
        if _is_local(url):
            return build_tag(tag, [(k, v) for k, v in attrs if k != link])
        return None


def convert_page_to_download(page: bytes, read_asset: ReadAsset, read_mermaid: ReadMermaid | None = None) -> bytes:
    """The page as one file to send to someone: its own images, scripts and stylesheets and the Mermaid it loads from
    the CDN written into it, so it reads offline, and links that lead only to this machine (another page, this server,
    a file beside it) left as plain text. As is when not UTF-8."""
    try:
        text = page.decode("utf-8")
    except UnicodeDecodeError:
        return page
    scanner = _DownloadScanner(text, read_asset, read_mermaid or fetch_mermaid)
    try:
        scanner.feed(text)
        scanner.close()
    except (AssertionError, ValueError):
        return page
    for start, end, piece in sorted(scanner.edits, key=lambda edit: edit[0], reverse=True):
        text = text[:start] + piece + text[end:]
    return text.encode("utf-8")


def convert_page_to_downloadable(page: bytes, url: str) -> bytes:
    """The served page told where its one-file copy is, ahead of the shared style that draws the link to it."""
    style = f'<style id="{DOC_STYLE_ID}"'.encode()
    at = page.find(style)
    if at < 0:
        return page
    return page[:at] + f'<script {ADDED}="download">window.bridgeDownload="{url}";</script>'.encode() + page[at:]
