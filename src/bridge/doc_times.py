from bridge.doc_nav import ADDED, NAV_MAX_BYTES, find_insert_point_after_body
from bridge.pins import map_ms_to_short_when

TIMES_STYLE = "margin:0 0 8px;font:12px/1.4 system-ui,sans-serif;color:#767676"


def convert_page_to_timed(page: bytes, created_at: int, updated_at: int, now: int) -> bytes:
    """The page with a 'Created … · Updated …' line where the shared style goes: after its real <body> tag, else after
    its head or doctype. As is when it is too large to scan, not UTF-8 or not readable as HTML."""
    if len(page) > NAV_MAX_BYTES:
        return page
    try:
        text = page.decode("utf-8")
    except UnicodeDecodeError:
        return page
    at = find_insert_point_after_body(text)
    if at is None:
        return page
    words = f"Created {map_ms_to_short_when(created_at, now)} · Updated {map_ms_to_short_when(updated_at, now)}"
    line = f'<div {ADDED}="times" style="{TIMES_STYLE}">{words}</div>'
    return (text[:at] + line + text[at:]).encode("utf-8")
