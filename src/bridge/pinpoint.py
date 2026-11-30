"""Pinpoint reports from the owner's browser: a circled spot and a note on the dashboard, a /p page or a review doc,
saved under the state folder and handed to the session that owns the page as the owner's message."""

import email
import email.policy
import hashlib
import hmac
import html
import json
import re
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import cast

from bridge.config import Config, state_dir
from bridge.doc_nav import ADDED
from bridge.host_workers import HOST_KIND_PREFIX
from bridge.pages import find_page, map_request_path_to_slug
from bridge.review_owner import find_owner_of_ref

MAX_PINPOINT_FILES = 50
"""A screenshot and a crop per circle: far more than anyone circles, and it bounds the files one request writes."""
MAX_PINPOINT_BYTES = 25 * 1024 * 1024
"""The library's own local receiver takes this much, so a report it would save is never refused here: a 5K frame
as Safari's JPEG and a crop per circle stay well under it, and only one loopback request is held in memory at a time."""
NOTE_IN_MESSAGE_CHARS = 300
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_RESERVED = frozenset({"report.json", "note.md"})
_OWN_IMAGE_SRC = re.compile(rb"""(<img\b[^>]*?\bsrc\s*=\s*)(["'])(\w[\w.-]*)\2""", re.IGNORECASE)
_BASE_TAG = re.compile(rb"<base\b", re.IGNORECASE)


class PinpointError(ValueError):
    pass


@dataclass(frozen=True)
class Delivery:
    handles: tuple[str, ...]
    """The page's owner first, then the assistant; the first one that can take a message gets it."""
    where: str


def bundle_file() -> Traversable:
    """Deploy copies the pinned library build here; a checkout or an install without it has no pinpoint."""
    return files("bridge").joinpath("web/pinpoint.iife.js")


def convert_page_to_pinpointed(page: bytes, attrs: str = "") -> bytes:
    """The page with the widget's loader just before its last </body>, or at the end, when the bundle is installed."""
    if not bundle_file().is_file():
        return page
    tag = f'<script {ADDED}="pinpoint" src="/pinpoint.js"{attrs}></script>'.encode()
    at = page.lower().rfind(b"</body>")
    return page + tag if at < 0 else page[:at] + tag + page[at:]


def build_doc_key(secret: str, repo: str, number: int) -> str:
    return hmac.new(secret.encode(), f"{repo.lower()}#{number}".encode(), hashlib.sha256).hexdigest()


def convert_doc_to_pinpointed(doc: bytes, repo: str, number: int, key: str) -> bytes:
    """A review doc's opaque origin can post its report and re-read its own images for the snapshot only with its key,
    so another doc or an outside site cannot do either."""
    if not bundle_file().is_file():
        return doc
    # Under a <base> a bare name may point at another site, which would then get the key.
    if not _BASE_TAG.search(doc):
        doc = _OWN_IMAGE_SRC.sub(
            lambda m: m.group(1) + m.group(2) + m.group(3) + f"?k={key}".encode() + m.group(2), doc
        )
    url = html.escape(f"/api/pinpoint?doc={repo}/{number}")
    return convert_page_to_pinpointed(doc, f' data-key="{key}" data-url="{url}"')


def map_form_to_report(body: bytes, content_type: str) -> tuple[dict[str, object], list[tuple[str, bytes]]]:
    """The library's multipart form: a "report" JSON field and one "file" field per image, names checked as the
    library's own receivers check them before anything touches the disk."""
    if not content_type.lower().startswith("multipart/form-data"):
        raise PinpointError("expected multipart/form-data")
    form = email.message_from_bytes(
        f"Content-Type: {content_type}\r\n\r\n".encode("latin-1", "replace") + body, policy=email.policy.HTTP
    )
    report: dict[str, object] | None = None
    found: list[tuple[str, bytes]] = []
    taken = set(_RESERVED)
    for part in form.iter_parts() if form.is_multipart() else ():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes):
            raise PinpointError("a form field could not be read")
        if name == "report":
            try:
                parsed = _map_json_to_encodable(json.loads(data))
            except ValueError as error:
                raise PinpointError("report is not JSON") from error
            if not isinstance(parsed, dict):
                raise PinpointError("report is not an object")
            report = cast(dict[str, object], parsed)
            if not isinstance(report.get("note"), str):
                raise PinpointError("report has no note")
        elif name == "file":
            file_name = part.get_filename() or ""
            if not _SAFE_NAME.fullmatch(file_name) or ".." in file_name or file_name.casefold() in taken:
                raise PinpointError(f"bad file name: {file_name[:100]}")
            if len(found) == MAX_PINPOINT_FILES:
                raise PinpointError(f"more than {MAX_PINPOINT_FILES} files")
            taken.add(file_name.casefold())
            found.append((file_name, data))
    if report is None:
        raise PinpointError("missing report field")
    return report, found


def _map_json_to_encodable(value: object) -> object:
    """The library cuts page text by UTF-16 units, so half an emoji arrives as a lone surrogate, which no file or
    database row can hold; it becomes "?"."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode()
    if isinstance(value, list):
        return [_map_json_to_encodable(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        return {str(k): _map_json_to_encodable(v) for k, v in cast(dict[object, object], value).items()}
    return value


def write_report_folder(report: dict[str, object], found: list[tuple[str, bytes]], at_s: float) -> Path:
    """<state>/pinpoint/<YYYYMMDD-HHMMSS>-<note start>/ with report.json, note.md and the images, as the library's own
    receivers lay it out; outside every checkout, so a screenshot is never committed by accident."""
    note = str(report["note"])
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(at_s))
    slug = re.sub(r"[\W_]+", "-", note.lower()).strip("-")[:40].rstrip("-")
    base = state_dir() / "pinpoint" / (f"{stamp}-{slug}" if slug else stamp)
    base.parent.mkdir(parents=True, exist_ok=True)
    folder, n = base, 2
    while True:
        try:
            folder.mkdir()
            break
        except FileExistsError:
            folder, n = base.with_name(f"{base.name}-{n}"), n + 1
    (folder / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (folder / "note.md").write_text(map_report_to_note(report, [name for name, _ in found]), encoding="utf-8")
    for name, data in found:
        (folder / name).write_bytes(data)
    return folder


def map_report_to_note(report: dict[str, object], names: list[str]) -> str:
    lines = [f"# Pinpoint {report.get('createdAt', '')}", "", str(report["note"]) or "(no note)", ""]
    if (url := _read_text(report, "page", "url")) is not None:
        lines.append(f"- Page: {url}")
    if (selected := _read_text(report, "selection", "text")) is not None:
        lines.append(f'- Selected text: "{" ".join(selected.split())[:300]}"')
    if names:
        lines.append(f"- Files: {', '.join(names)}")
    return "\n".join(lines) + "\n"


def find_delivery(
    conn: sqlite3.Connection, config: Config, report: dict[str, object], doc: tuple[str, int] | None = None
) -> Delivery:
    """A review doc's report goes to its PR's owner, a /p page's to the session that registered it, the rest to the
    assistant. The page address is the browser's own; a wrong one only picks which of our sessions reads the report."""
    path = urllib.parse.urlsplit(_read_text(report, "page", "url") or "").path
    assistant = config.assistant_handle
    if doc is not None:
        repo, number = doc
        # Only a known owner: a guessed one could be any session that mentioned the PR, and this is the owner's message.
        found_owner = find_owner_of_ref(conn, config, f"pr:{repo}#{number}", "", owned_only=True)
        owner = () if found_owner is None or _is_on_a_host(conn, found_owner.handle) else (found_owner.handle,)
        return Delivery((*owner, assistant), f"the review doc /reviews/{repo}/{number}/doc")
    if path.startswith("/p/"):
        slug = map_request_path_to_slug("/p/" + path.removeprefix("/p/").partition("/")[0])
        found = find_page(conn, slug) if slug else None
        if found is not None:
            owner = () if _is_on_a_host(conn, found.created_by) else (found.created_by,)
            return Delivery((*owner, assistant), f"page {found.slug}")
    # Not the path itself: a message naming an unregistered /p/ page is refused.
    return Delivery((assistant,), "the dashboard" if path in ("", "/", "/guild") else "a page bridge does not know")


def _is_on_a_host(conn: sqlite3.Connection, handle: str) -> bool:
    """A worker on a remote host cannot open the report folder on this machine. A renamed one is found by its old
    handle as delivery finds it."""
    row = conn.execute(
        """
        SELECT 1 FROM surfaces s JOIN instances i ON i.surface = s.surface AND i.ended_at IS NULL
        WHERE i.kind LIKE ? || '%' AND (
            s.handle = ?
            OR (NOT EXISTS (SELECT 1 FROM surfaces WHERE handle = ?)
                AND s.surface = (SELECT surface FROM handle_aliases WHERE handle = ?))
        )
        """,
        (HOST_KIND_PREFIX, handle, handle, handle),
    ).fetchone()
    return row is not None


def _read_text(value: object, *keys: str) -> str | None:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = cast(dict[str, object], value).get(key)
    return value if isinstance(value, str) else None


def map_report_to_message(where: str, note: str, folder: Path) -> str:
    note = " ".join(note.split())
    if len(note) > NOTE_IN_MESSAGE_CHARS:
        note = note[: NOTE_IN_MESSAGE_CHARS - 1] + "…"
    return (
        f"Pinpoint on {where}: {note or '(no note)'}\n"
        f"Report: {folder}/ (note.md first, then screenshot and a crop per circled spot)"
    )
