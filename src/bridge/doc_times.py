import re

from bridge.doc_nav import ADDED, NAV_MAX_BYTES, find_insert_point_after_body
from bridge.pins import map_known_to_created_word, map_ms_to_short_when

TIMES_STYLE = "margin:0 0 8px;font:12px/1.4 system-ui,sans-serif;color:#767676"
# A served copy saved back as the source still holds its line, and not every route cleans what it reads.
_TIMES_LINE_RE = re.compile(rf'<div {ADDED}="times"[^>]*>[^<]*</div>')


def convert_page_to_timed(page: bytes, created_at: int, created_known: bool, updated_at: int, now: int) -> bytes:
    """The page with a 'Created … · Updated …' line right after its own <body> tag; without one, or when too large to
    scan, at its very end, as put any earlier it could close the implicit head. As is when not UTF-8."""
    try:
        text = _TIMES_LINE_RE.sub("", page.decode("utf-8"))
    except UnicodeDecodeError:
        return page
    at = find_insert_point_after_body(text) if len(page) <= NAV_MAX_BYTES else None
    if at is None:
        at = len(text)
    created = f"{map_known_to_created_word(created_known)} {map_ms_to_short_when(created_at, now)}"
    # An entity: a page may declare an encoding other than UTF-8.
    words = f"{created} &middot; Updated {map_ms_to_short_when(updated_at, now)}"
    line = f'<div {ADDED}="times" style="{TIMES_STYLE}">{words}</div>'
    return (text[:at] + line + text[at:]).encode("utf-8")
