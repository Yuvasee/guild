from contextlib import closing
from pathlib import Path

import pytest
from conftest import BridgeEnv
from test_page_download import Server, server  # noqa: F401  # pyright: ignore[reportUnusedImport]

from bridge import serve
from bridge.doc_nav import DOC_ICON, NAV_MAX_BYTES, PAGE_ICON, convert_page_to_iconed, remove_injected_parts
from bridge.pages import add_page

ADDED_LINK = f'<link data-bridge-added="icon" rel="icon" href="{PAGE_ICON}">'


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('<!doctype html><html><head lang="en">', '<meta charset="utf-8"></head><body>x</body></html>'),
        ("<!doctype html><html>", "<title>x</title><p>y"),
        ("<!DOCTYPE html>", "<title>x</title>"),
        ("", "<p>y"),
        ("\ufeff", "<title>x</title>"),
        ("", "<textarea><head></head></textarea>"),
        ("<head>", "<title>a <link rel=icon></title></head>"),
        ("<head>", "<script>'<link rel=icon>'</script><template><link rel=icon></template></head>"),
        ("<head>", '<link rel="apple-touch-icon" href="a.png"></head>'),
    ],
)
def test_the_icon_goes_at_the_start_of_the_head(before: str, after: str) -> None:
    served = convert_page_to_iconed((before + after).encode(), PAGE_ICON).decode()

    assert served == before + ADDED_LINK + after
    assert remove_injected_parts(served)[0] == before + after
    assert remove_injected_parts(served.replace(ADDED_LINK, ADDED_LINK[:-1] + " />"))[0] == before + after


@pytest.mark.parametrize(
    "link",
    [
        '<link rel="icon" href="a.png">',
        "<link rel='shortcut icon' href='a.ico'>",
        '<LINK REL="Icon" HREF="a.svg"/>',
    ],
)
def test_a_page_with_its_own_icon_gets_nothing(link: str) -> None:
    page = f"<!doctype html><head>{link}</head><body></body>".encode()

    assert convert_page_to_iconed(page, PAGE_ICON) == page


def test_a_large_page_gets_the_icon_too() -> None:
    page = b"<head></head><body>" + b"x" * NAV_MAX_BYTES

    assert convert_page_to_iconed(page, PAGE_ICON) == b"<head>" + ADDED_LINK.encode() + page[len(b"<head>") :]


def test_bytes_that_are_not_utf8_are_kept() -> None:
    assert convert_page_to_iconed(b"<head></head>\xff", PAGE_ICON) == b"<head>" + ADDED_LINK.encode() + b"</head>\xff"


def test_served_pages_and_review_docs_carry_their_icons_and_the_files_stay_as_they_were(
    bridge_env: BridgeEnv,
    server: Server,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "plan"
    source.mkdir()
    html = "<!doctype html><head><title>Plan</title></head><body></body>"
    (source / "index.html").write_text(html)
    (source / "other.html").write_text(html)
    (source / "data.txt").write_text(html)
    with closing(bridge_env.connect()) as conn:
        add_page(conn, "plan", "Plan", str(source), None, False, "alex", 1000)

    def serve_doc(*_: object) -> bytes:
        return html.encode()

    monkeypatch.setattr(serve, "map_doc_to_served", serve_doc)

    for path in ("/p/plan/", "/p/plan/other.html"):
        assert server.get(path)[2].count(PAGE_ICON.encode()) == 1, path
    doc = server.get("/reviews/Org/app/7/doc")[2]
    assert doc.count(DOC_ICON.encode()) == 1 and PAGE_ICON.encode() not in doc
    assert server.get("/p/plan/data.txt")[2] == html.encode()
    assert (source / "index.html").read_text() == html
