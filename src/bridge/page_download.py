import base64
import re
import urllib.parse
from collections.abc import Callable
from html.parser import HTMLParser

from bridge.doc_nav import ADDED, DOC_STYLE_ID, build_tag

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_INERT_TAGS = ("template", "textarea")
_LINK_ATTRIBUTE = {"a": "href", "area": "href", "link": "href"} | dict.fromkeys(
    ("img", "script", "iframe", "source", "video", "audio", "embed"), "src"
)

ReadAsset = Callable[[str], tuple[str, bytes] | None]
"""A file the page names by a relative path: its content type and bytes; None when there is no such file."""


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

    def __init__(self, text: str, read_asset: ReadAsset) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.read_asset = read_asset
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.edits: list[tuple[int, int, str]] = []
        self.inert = 0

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

    def _open(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> None:
        if tag in _INERT_TAGS and not closed:
            self.inert += 1
        if self.inert:
            return
        line, column = self.getpos()
        at = self.line_starts[line - 1] + column
        end = at + len(self.get_starttag_text() or "")
        named = dict(attrs)
        piece = self._change(tag, attrs, named)
        if piece is not None:
            self.edits.append((at, end, piece))

    def _change(self, tag: str, attrs: list[tuple[str, str | None]], named: dict[str, str | None]) -> str | None:
        link = _LINK_ATTRIBUTE.get(tag)
        url = named.get(link) if link is not None else None
        if link is None or url is None:
            return None
        if tag == "img" and (found := self._read(url)) is not None:
            data = f"data:{found[0]};base64,{base64.b64encode(found[1]).decode()}"
            return build_tag(tag, [(k, data if k == "src" else v) for k, v in attrs if k != "srcset"])
        if tag == "script" and (found := self._read(url)) is not None:
            script = found[1].decode("utf-8", "replace").replace("</script", "<\\/script")
            return build_tag(tag, [(k, v) for k, v in attrs if k not in ("src", "integrity", "crossorigin")]) + script
        stylesheet = "stylesheet" in (named.get("rel") or "").lower().split()
        if tag == "link" and stylesheet and (found := self._read(url)) is not None:
            css = found[1].decode("utf-8", "replace").replace("</style", "<\\/style")
            media = [("media", named["media"])] if named.get("media") else []
            return build_tag("style", media) + css + "</style>"
        if _is_local(url):
            return build_tag(tag, [(k, v) for k, v in attrs if k != link])
        return None


def convert_page_to_download(page: bytes, read_asset: ReadAsset) -> bytes:
    """The page as one file to send to someone: its own images, scripts and stylesheets inlined, and links that lead
    only to this machine (another page, this server, a file beside it) left as plain text. As is when not UTF-8."""
    try:
        text = page.decode("utf-8")
    except UnicodeDecodeError:
        return page
    scanner = _DownloadScanner(text, read_asset)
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
