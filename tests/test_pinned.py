import json
import os
import re
import sqlite3
from collections.abc import Generator
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from conftest import BridgeEnv, http_request

from bridge import serve
from bridge.db import MIGRATIONS, connect
from bridge.pages import add_page, archive_page, set_page_url
from bridge.pinned import (
    PAGE_SIZE,
    PinnedRequest,
    list_pinned_items,
    map_query_string_to_request,
    map_slice_to_page,
    set_item_star,
)
from bridge.pins import add_pin, archive_pin, map_ms_to_short_when, record_artifact_publish

ARTIFACT = "https://claude.ai/artifact/Ex4mpleArtifactId00004"


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection]:
    c = connect(tmp_path / "bridge.db")
    yield c
    c.close()


@pytest.fixture
def source(tmp_path: Path) -> str:
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "index.html").write_text("<html></html>")
    os.utime(folder / "index.html", (0, 0))
    return str(folder)


def keys(conn: sqlite3.Connection, request: PinnedRequest) -> list[str]:
    return [item.key for item in list_pinned_items(conn, request).items]


def test_pins_and_pages_interleave_newest_first(conn: sqlite3.Connection, source: str) -> None:
    oldest = add_pin(conn, "Release", "link", "https://x.example/r", None, "alex", 1000)
    add_page(conn, "report", "Report", source, None, False, "alex", 2000)
    newest = add_pin(conn, "Logs", "cmd", "kubectl logs", None, "alex", 3000)
    add_page(conn, "gone", "Gone", source, None, False, "alex", 4000)
    archive_page(conn, "gone", 5000)
    unpinned = add_pin(conn, "Old", "note", "x", None, "alex", 6000)
    archive_pin(conn, unpinned.id, "alex", 7000)

    assert keys(conn, PinnedRequest()) == [f"pin-{newest.id}", "page-report", f"pin-{oldest.id}"]
    set_page_url(conn, "report", ARTIFACT, 8000)
    assert keys(conn, PinnedRequest()) == ["page-report", f"pin-{newest.id}", f"pin-{oldest.id}"]
    assert list_pinned_items(conn, PinnedRequest()).total == 3


def test_kind_filter_shows_only_pins_or_only_pages(conn: sqlite3.Connection, source: str) -> None:
    pin = add_pin(conn, "Release", "link", "https://x.example/r", None, "alex", 1000)
    add_page(conn, "report", "Report", source, None, False, "alex", 2000)

    assert keys(conn, PinnedRequest(kind="pin")) == [f"pin-{pin.id}"]
    assert keys(conn, PinnedRequest(kind="page")) == ["page-report"]


def test_search_is_case_insensitive_over_pin_and_page_fields(conn: sqlite3.Connection, source: str) -> None:
    by_title = add_pin(conn, "Prod LOGS", "cmd", "kubectl logs", None, "alex", 1000)
    by_body = add_pin(conn, "Tail", "cmd", "stern api-logs", None, "alex", 2000)
    by_source = add_pin(conn, "Runbook", "note", "wiki page", "Ask #64 logs", "alex", 3000)
    add_pin(conn, "Other", "note", "nothing here", "alex", "logs-by-nobody", 4000)
    add_page(conn, "weekly-logs", "Weekly", source, None, False, "alex", 5000)
    add_page(conn, "audit", "Access Logs audit", source, None, False, "alex", 6000)
    add_page(conn, "plain", "Plain", source, None, False, "logs-author", 7000)

    found = keys(conn, PinnedRequest(query="logs"))
    assert found == ["page-audit", "page-weekly-logs", f"pin-{by_source.id}", f"pin-{by_body.id}", f"pin-{by_title.id}"]
    assert keys(conn, PinnedRequest(query="LOGS", kind="page")) == ["page-audit", "page-weekly-logs"]
    assert keys(conn, PinnedRequest(query="no such thing")) == []


def test_offset_and_limit_page_through_the_stream(conn: sqlite3.Connection, source: str) -> None:
    for n in range(PAGE_SIZE + 5):
        add_pin(conn, f"Pin {n}", "note", "x", None, "alex", 1000 + 2 * n)
    add_page(conn, "report", "Report", source, None, False, "alex", 1000 + 2 * (PAGE_SIZE + 2) + 1)

    first = list_pinned_items(conn, PinnedRequest())
    rest = list_pinned_items(conn, PinnedRequest(offset=PAGE_SIZE))
    assert len(first.items) == PAGE_SIZE and len(rest.items) == 6 and first.total == rest.total == PAGE_SIZE + 6
    every = [item.key for item in first.items + rest.items]
    assert len(set(every)) == PAGE_SIZE + 6 and every.index("page-report") == 2
    assert keys(conn, PinnedRequest(offset=1, limit=2)) == every[1:3]
    assert keys(conn, PinnedRequest(offset=500)) == []


@pytest.mark.parametrize(
    ("query_string", "expected"),
    [
        ("", PinnedRequest()),
        ("q=+Logs+&kind=page&offset=30&limit=60", PinnedRequest("Logs", "page", 30, 60)),
        ("kind=&q=", PinnedRequest()),
        ("kind=pin&kind=page", PinnedRequest(kind="page")),
        ("starred=1", PinnedRequest(starred_only=True)),
        ("starred=", PinnedRequest()),
    ],
)
def test_query_strings_map_to_requests(query_string: str, expected: PinnedRequest) -> None:
    assert map_query_string_to_request(query_string) == expected


@pytest.mark.parametrize(
    "query_string",
    ["kind=note", "offset=-1", "limit=0", "limit=1001", "offset=x", "limit=٣", "starred=yes", "q=" + "x" * 201],
)
def test_bad_query_strings_are_refused(query_string: str) -> None:
    with pytest.raises(ValueError):
        map_query_string_to_request(query_string)


def test_page_cards_and_pins_escape_agent_text(conn: sqlite3.Connection, source: str) -> None:
    add_page(conn, "xss", "<img src=x onerror=alert(1)>", source, None, True, "<b>a</b>", 1000)
    add_pin(conn, "<script>alert(1)</script>", "note", "</p><i>", "<u>s</u>", "a&b", 2000)
    request = map_query_string_to_request("q=%3C")
    page = map_slice_to_page(list_pinned_items(conn, request), request)

    assert "<img" not in page and "<script>alert" not in page and "<b>a</b>" not in page and "<i>" not in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page and "by &lt;b&gt;a&lt;/b&gt;" in page
    assert '<span class="badge">Page</span><a class="link" href="/p/xss">' in page
    assert 'data-total="2"' in page


def test_empty_text_follows_the_request(conn: sqlite3.Connection) -> None:
    for request, text in (
        (PinnedRequest(), "Nothing pinned yet."),
        (PinnedRequest(kind="page"), "No pages yet."),
        (PinnedRequest(query="x"), "Nothing matches."),
    ):
        assert f'<p id="empty" class="empty">{text}</p>' in map_slice_to_page(list_pinned_items(conn, request), request)


def test_pinned_api_and_page_are_served(bridge_env: BridgeEnv, dashboard: str, tmp_path: Path) -> None:
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "index.html").write_text("<html></html>")
    with closing(bridge_env.connect()) as db:
        pin = add_pin(db, "<i>Release</i>", "cmd", "make release", "ask #64", "alex", 1000)
        add_page(db, "report", "Weekly report", str(folder), ARTIFACT, True, "alex", 2000)

    data = json.loads(http_request(dashboard + "/api/pinned?q=release&limit=5"))
    assert data["total"] == 1 and [item["key"] for item in data["items"]] == [f"pin-{pin.id}"]
    assert "&lt;i&gt;Release&lt;/i&gt;" in data["items"][0]["html"] and "data-copy" in data["items"][0]["html"]
    both = json.loads(http_request(dashboard + "/api/pinned"))
    assert [item["key"] for item in both["items"]] == ["page-report", f"pin-{pin.id}"]
    assert "kind is one of" in http_request(dashboard + "/api/pinned?kind=x", expect=400)

    page = http_request(dashboard + "/pinned?q=weekly")
    assert 'id="page-report"' in page and f'id="pin-{pin.id}"' not in page and 'id="search"' in page


def test_a_time_reads_as_clock_yesterday_weekday_or_date_in_the_dashboards_words() -> None:
    now_year = 2026
    now = int(datetime(now_year, 12, 2, 14, 5).timestamp() * 1000)

    def when(*parts: int) -> str:
        return map_ms_to_short_when(int(datetime(*parts).timestamp() * 1000), now)  # type: ignore[arg-type]

    assert when(now_year, 12, 2, 0, 3) == "00:03"
    assert when(now_year, 12, 1, 23, 59) == "Yesterday 23:59"
    assert when(now_year, 11, 29, 9, 7) == "Sun 09:07"
    assert when(now_year, 11, 25, 9, 7) == "25 Nov 09:07"
    assert when(now_year - 1, 12, 30, 14, 5) == f"30 Dec {now_year - 1} 14:05"


def test_a_page_in_pinned_shows_when_it_was_created_and_when_its_file_last_changed(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    folder = tmp_path / "page"
    folder.mkdir()
    (folder / "index.html").write_text("<title>x</title>")
    add_page(conn, "p", "A page", str(folder), None, False, "alex", 1_000_000_000_000)
    html = list_pinned_items(conn, PinnedRequest()).items[0].html
    assert "Created " in html and " · Updated " in html
    assert "Created <time datetime=" in html
    created = map_ms_to_short_when(1_000_000_000_000, int(datetime.now().timestamp() * 1000))
    assert f">{created}</time> · Updated " in html, "created is the registration time"
    assert html.count(created) == 1, "updated is the later file change, not the registration time"


def test_a_page_whose_file_changed_after_it_was_registered_sorts_and_pages_by_that_change(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    for slug in ("edited", "newer"):
        (tmp_path / slug).mkdir()
        (tmp_path / slug / "index.html").write_text("<title>x</title>")
    add_page(conn, "edited", "Edited", str(tmp_path / "edited"), None, False, "alex", 1_000_000_000_000)
    add_page(conn, "newer", "Newer", str(tmp_path / "newer"), None, False, "alex", 1_100_000_000_000)
    first = list_pinned_items(conn, PinnedRequest(kind="page", limit=1)).items
    assert [item.key for item in first] in (["page-edited"], ["page-newer"])
    both = [item.key for item in list_pinned_items(conn, PinnedRequest(kind="page")).items]
    assert [first[0].key] == both[:1], "the first page of one is the first of all"
    os.utime(tmp_path / "newer" / "index.html", (1_200_000_000, 1_200_000_000))
    os.utime(tmp_path / "edited" / "index.html", (1_300_000_000, 1_300_000_000))
    assert [i.key for i in list_pinned_items(conn, PinnedRequest(kind="page", limit=1)).items] == ["page-edited"]


def test_a_star_is_set_and_cleared_and_stays_after_a_reconnect(tmp_path: Path, source: str) -> None:
    with closing(connect(tmp_path / "star.db")) as db:
        pin = add_pin(db, "Release", "note", "x", None, "alex", 1000)
        add_page(db, "report", "Report", source, None, False, "alex", 2000)
        assert set_item_star(db, f"pin-{pin.id}", True, 3000) and set_item_star(db, "page-report", True, 3000)
    with closing(connect(tmp_path / "star.db")) as db:
        assert keys(db, PinnedRequest(starred_only=True)) == ["page-report", f"pin-{pin.id}"]
        cards = list_pinned_items(db, PinnedRequest()).items
        assert all('aria-pressed="true" aria-label="Star" title="Unstar">★' in item.html for item in cards)
        assert set_item_star(db, "page-report", False, 4000)
        assert keys(db, PinnedRequest(starred_only=True)) == [f"pin-{pin.id}"]
        assert (
            'aria-pressed="false" aria-label="Star" title="Star">☆'
            in list_pinned_items(db, PinnedRequest()).items[0].html
        )


def test_a_star_is_refused_for_a_missing_or_removed_item(conn: sqlite3.Connection, source: str) -> None:
    pin = add_pin(conn, "Old", "note", "x", None, "alex", 1000)
    archive_pin(conn, pin.id, "alex", 2000)
    add_page(conn, "gone", "Gone", source, None, False, "alex", 1000)
    archive_page(conn, "gone", 2000)

    for key in (f"pin-{pin.id}", "pin-999", "page-gone", "page-never"):
        assert not set_item_star(conn, key, True, 3000), key


def test_the_starred_filter_pages_and_combines_with_search_and_kind(conn: sqlite3.Connection, source: str) -> None:
    pins = [add_pin(conn, f"Pin {n}", "note", "x", None, "alex", 1000 + n) for n in range(6)]
    add_page(conn, "report", "Report", source, None, False, "alex", 500)
    for key in [f"pin-{pin.id}" for pin in pins[::2]] + ["page-report"]:
        set_item_star(conn, key, True, 3000)

    second = list_pinned_items(conn, PinnedRequest(offset=2, limit=2, starred_only=True))
    assert second.total == 4 and [item.key for item in second.items] == [f"pin-{pins[0].id}", "page-report"]
    assert keys(conn, PinnedRequest(kind="page", starred_only=True)) == ["page-report"]
    assert keys(conn, PinnedRequest(query="pin 4", starred_only=True)) == [f"pin-{pins[4].id}"]
    assert keys(conn, PinnedRequest(query="pin 5", starred_only=True)) == []


def test_a_starred_published_pin_stays_starred_as_its_registered_page(conn: sqlite3.Connection, source: str) -> None:
    pin = record_artifact_publish(conn, ARTIFACT, "Report", "alex", 1000)
    assert pin is not None
    set_item_star(conn, f"pin-{pin.id}", True, 2000)
    add_page(conn, "report", "Report", source, ARTIFACT, False, "alex", 3000)

    assert keys(conn, PinnedRequest(starred_only=True)) == ["page-report"]
    archive_page(conn, "report", 4000)
    add_page(conn, "report", "Another report", source, None, False, "alex", 5000)
    assert keys(conn, PinnedRequest(starred_only=True)) == []


def test_pins_and_pages_from_before_stars_read_as_unstarred(tmp_path: Path) -> None:
    before = next(i for i, m in enumerate(MIGRATIONS) if "starred_at" in m)
    with closing(sqlite3.connect(tmp_path / "old.db")) as raw:
        for migration in MIGRATIONS[:before]:
            raw.executescript(migration)
        raw.execute(f"PRAGMA user_version = {before}")
        raw.execute(
            "INSERT INTO pins (title, kind, body, pinned_by, created_at) VALUES ('Old', 'note', 'x', 'alex', 1000)"
        )
        raw.execute(
            "INSERT INTO pages (slug, title, source_dir, created_by, updated_at, created_at)"
            " VALUES ('old', 'Old', '/nowhere', 'alex', 1000, 1000)"
        )
        raw.commit()

    with closing(connect(tmp_path / "old.db")) as db:
        assert len(keys(db, PinnedRequest())) == 2 and keys(db, PinnedRequest(starred_only=True)) == []
        assert set_item_star(db, "page-old", True, 2000)
        assert keys(db, PinnedRequest(starred_only=True)) == ["page-old"]


def test_the_star_endpoint_saves_for_the_dashboard_only(bridge_env: BridgeEnv, dashboard: str) -> None:
    with closing(bridge_env.connect()) as db:
        pin = add_pin(db, "Release", "note", "x", None, "alex", 1000)
    url = f"{dashboard}/api/pinned/pin-{pin.id}/star"

    http_request(url, post=True, data={"starred": True}, headers={"Sec-Fetch-Site": "cross-site"}, expect=403)
    http_request(url, post=True, data={"starred": "yes"}, expect=400)
    http_request(f"{dashboard}/api/pinned/pin-999/star", post=True, data={"starred": True}, expect=409)
    http_request(f"{dashboard}/api/pinned/surface-1/star", post=True, data={"starred": True}, expect=404)
    assert json.loads(http_request(dashboard + "/api/pinned?starred=1"))["total"] == 0
    http_request(url, post=True, data={"starred": True})
    assert json.loads(http_request(dashboard + "/api/pinned?starred=1"))["total"] == 1
    assert 'id="starred" class="chip" aria-pressed="true"' in http_request(dashboard + "/pinned?starred=1")
    http_request(url, post=True, data={"starred": False})
    assert "Nothing starred yet." in http_request(dashboard + "/pinned?starred=1")


def test_pinned_has_the_dashboards_header_and_paints_in_the_saved_theme(bridge_env: BridgeEnv, dashboard: str) -> None:
    web = Path(serve.__file__).parent / "web"
    guild_script = re.search(r'<script id="theme-first">.*?</script>', (web / "guild.html").read_text(), re.S)
    plain = http_request(dashboard + "/pinned")
    assert guild_script is not None and guild_script.group(0) in plain, "the same first-paint script as the dashboard"
    assert 'data-bridge-added="theme"' not in plain
    for part in ('id="brand" href="/"', 'href="/pinned" aria-current="page"', 'href="/dreams"', 'href="/stats"'):
        assert part in plain, part
    assert plain.index('id="sections"') < plain.index('id="theme-switch"') < plain.index("<main>")
    assert plain.count("data-theme-choice=") == 3 and "@media (prefers-color-scheme" not in plain

    (bridge_env.state_dir / "theme").write_text("dark\n")
    told = '<script data-bridge-added="theme">window.bridgeTheme="dark";</script><script id="theme-first">'
    assert told in http_request(dashboard + "/pinned?starred=1")


def test_pinned_has_the_dashboards_menu_and_leads_buttons_and_shows_their_panels_from_the_dashboard(
    bridge_env: BridgeEnv, dashboard: str
) -> None:
    web = Path(serve.__file__).parent / "web"
    guild = (web / "guild.html").read_text()
    plain = http_request(dashboard + "/pinned")
    for button in (
        '<details id="more-sections" class="pop"><summary>Menu ▾</summary>',
        '<details id="leads" class="pop"><summary>Leads ▾</summary>',
    ):
        assert button in guild and button in plain, button
    assert (
        plain.index('id="bar-end"')
        < plain.index('id="more-sections"')
        < plain.index('id="leads"')
        < plain.index('id="theme-switch"')
    )
    assert '<iframe id="bar-panels" src="/#bar-panels"' in plain
    assert '<span id="warn" class="warn" hidden></span>' in plain and '<span id="fresh"></span>' in plain
    # Copied from the dashboard, so the buttons look the same: change both together.
    for selector in (
        ".pop > summary {",
        "#bar-end > details > summary {",
        "#bar-end > details[open] > summary {",
        "#leads > summary .stuck",
    ):
        rule = next(line for line in guild.splitlines() if line.startswith(selector))
        assert rule in plain.splitlines(), selector
    dashboard_page = http_request(dashboard + "/")
    assert "barPanelsMode" in dashboard_page and 'location?.hash === "#bar-panels"' in dashboard_page
