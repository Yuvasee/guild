from bridge.doc_nav import ADDED
from bridge.pins import map_ms_to_short_when

TIMES_STYLE = "margin:0 0 8px;font:12px/1.4 system-ui,sans-serif;color:#767676"


def convert_page_to_timed(page: bytes, created_at: int, updated_at: int, now: int) -> bytes:
    """The page with a 'Created … · Updated …' line right after its <body> tag, or on top without one."""
    words = f"Created {map_ms_to_short_when(created_at, now)} · Updated {map_ms_to_short_when(updated_at, now)}"
    line = f'<div {ADDED}="times" style="{TIMES_STYLE}">{words}</div>'.encode()
    lower = page.lower()
    start = lower.find(b"<body")
    end = lower.find(b">", start) + 1 if start >= 0 else 0
    return page[:end] + line + page[end:] if start >= 0 and end > 0 else line + page
