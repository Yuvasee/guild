import threading
import urllib.error
import urllib.request
from collections.abc import Generator
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import BridgeEnv
from test_reviews import CONFIG, make_pr, ready_view, setup_pr

from bridge import sandbox_card
from bridge.db import transaction
from bridge.review_github import GitHubError
from bridge.reviews import store_open_prs
from bridge.sandbox_card import (
    NO_HOW_TO_TEST,
    build_card,
    parse_sandbox_comment,
    read_how_to_test,
)
from bridge.serve import DashboardHandler, DashboardState

PASSWORD = "fake-pass-alpha"
COMMENT = f"""### 🚀 Sandbox Ready

**App:** https://pr-7.sandbox.example.test
**Chat:** https://chat.pr-7.sandbox.example.test
**Namespace:** `pr-7`
**Image:** `registry.example.test/app:abc123`

<!-- sandbox-logins -->
**Logins** (verified by the [setup job](https://example.test/run/1)):
- Admin: `admin@example.test` / `{PASSWORD}`
- Member: `member@example.test` / `fake-pass-beta`
<!-- /sandbox-logins -->
"""
DOC = """<h1>Doc</h1><h2>In short</h2><p>Words.</p>
<h2>How to test</h2><p>In the sandbox app:</p>
<ol><li>Open <b>Settings</b>.</li>
<li>Click <code>Export</code>; a file downloads. \u2192 the file lands in Downloads.</li></ol>
<h2>Where to look</h2><p>Files.</p>"""


def test_the_parser_reads_links_namespace_image_and_every_login() -> None:
    details = parse_sandbox_comment(COMMENT)
    assert (details.app, details.chat) == (
        "https://pr-7.sandbox.example.test",
        "https://chat.pr-7.sandbox.example.test",
    )
    assert (details.namespace, details.image) == ("pr-7", "registry.example.test/app:abc123")
    assert [(x.role, x.user, x.password) for x in details.logins] == [
        ("Admin", "admin@example.test", PASSWORD),
        ("Member", "member@example.test", "fake-pass-beta"),
    ]


def test_how_to_test_is_the_section_up_to_the_next_h2_and_empty_without_one() -> None:
    assert read_how_to_test(DOC) == (
        ("In the sandbox app:", False),
        ("Open Settings.", True),
        ("Click Export; a file downloads. \u2192 the file lands in Downloads.", True),
    )
    assert read_how_to_test("<h2>In short</h2><p>x</p>") == ()


FOLD_DOC = (
    "<h2>In short</h2><p>x</p>"
    "<details><summary>How to test on the sandbox (6 steps)</summary>"
    "<p>Sign in first.</p><ol><li>Open Reports.</li><li>Click Run \u2192 a table appears.</li></ol>"
    "</details><h2>Checks</h2><ol><li>unrelated</li></ol>"
)
NESTED_FOLD_DOC = (
    "<details><summary>Checks</summary><ol><li>unrelated</li></ol></details>"
    "<details><summary>HOW TO TEST it</summary><ol><li>Open Reports.</li></ol>"
    "<details><summary>More</summary><ol><li>Click Run.</li></ol></details>"
    "<ol><li>Read the table.</li></ol></details><ol><li>after the fold</li></ol>"
)


def test_how_to_test_in_a_details_fold_ends_with_that_fold() -> None:
    assert read_how_to_test(FOLD_DOC) == (
        ("Sign in first.", False),
        ("Open Reports.", True),
        ("Click Run \u2192 a table appears.", True),
    )
    assert read_how_to_test("<details><summary>Other</summary><ol><li>x</li></ol></details>") == ()


def test_how_to_test_fold_keeps_a_nested_details_and_stops_at_the_outer_close() -> None:
    assert read_how_to_test(NESTED_FOLD_DOC) == (
        ("Open Reports.", True),
        ("More", False),
        ("Click Run.", True),
        ("Read the table.", True),
    )


def test_a_summary_outside_a_details_or_a_stray_close_does_not_start_or_end_the_section() -> None:
    assert read_how_to_test("<summary>How to test</summary><ol><li>x</li></ol>") == ()
    assert read_how_to_test(
        "</details><h2>How to test</h2><ol><li>Open.</li></ol></details><ol><li>Two.</li></ol>"
    ) == (
        ("Open.", True),
        ("Two.", True),
    )
    assert read_how_to_test("<details><summary>How to testify</summary><ol><li>x</li></ol></details>") == ()


def test_other_summaries_and_headings_inside_a_how_to_test_section_stay_in_it() -> None:
    h2_doc = (
        "<h2>How to test</h2><ol><li>One.</li></ol><details><summary>Tip</summary><p>Wait.</p></details><h2>End</h2>"
    )
    assert read_how_to_test(h2_doc) == (("One.", True), ("Tip", False), ("Wait.", False))
    fold_doc = "<details><summary>How to test</summary><h2>Part</h2><ol><li>One.</li></ol></details>"
    assert read_how_to_test(fold_doc) == (("One.", True),)


def test_the_card_shows_links_logins_with_copy_buttons_the_doc_and_the_section(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_comment(monkeypatch, COMMENT)
    page = build_card("Org/app", 7, "Add export", DOC, "/reviews/Org/app/7/doc")
    assert '<a href="https://pr-7.sandbox.example.test"' in page
    assert f"<code>{PASSWORD}</code>" in page and f'data-copy="{PASSWORD}"' in page
    assert '<a href="/reviews/Org/app/7/doc"' in page
    assert (
        '<li>Click Export; a file downloads. <span class="exp">\u2192 the file lands in Downloads.</span></li>' in page
    )
    assert "<h1>Add export</h1>" in page and "GitHub #7" in page and NO_HOW_TO_TEST not in page


def test_the_card_says_so_when_the_doc_has_no_section_or_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_comment(monkeypatch, COMMENT)
    assert NO_HOW_TO_TEST in build_card("Org/app", 7, "Add export", "<h2>In short</h2>", "/d")
    page = build_card("Org/app", 7, "Add export", None, None)
    assert NO_HOW_TO_TEST in page and "no review doc yet" in page


def test_the_card_says_why_when_gh_fails_or_the_pr_has_no_details_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(repo: str, number: int) -> str:
        raise GitHubError("gh failed: timed out")

    monkeypatch.setattr(sandbox_card, "fetch_sandbox_comment", fail)
    assert "could not read the sandbox comment: gh failed: timed out" in build_card(
        "Org/app", 7, "Add export", DOC, None
    )
    fake_comment(monkeypatch, None)
    assert "this PR has no sandbox details comment yet" in build_card("Org/app", 7, "Add export", DOC, None)


def test_the_latest_details_comment_is_picked_from_one_gh_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def gh(args: list[str], timeout_s: float) -> str:
        calls.append(args)
        return '"old"\n"new"\n'

    monkeypatch.setattr(sandbox_card, "run_gh", gh)
    assert sandbox_card.fetch_sandbox_comment("Org/app", 7) == "new"
    assert len(calls) == 1 and "repos/Org/app/issues/7/comments" in calls[0]


def test_a_crafted_comment_cannot_inject_markup_through_a_login_role_or_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    crafted = COMMENT.replace("- Member:", "- <script>alert(1)</script>:").replace(
        "https://pr-7.sandbox.example.test", "javascript:alert(1)"
    )
    fake_comment(monkeypatch, crafted)
    page = build_card("Org/app", 7, "T", DOC, None)
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page
    assert 'href="javascript:' not in page


def test_how_to_test_keeps_line_breaks_of_a_br_or_a_pre_and_joins_wrapped_source_lines() -> None:
    doc = (
        "<h3>How to test it</h3><p>Run<br>two commands,\nthen look.</p>"
        "<pre>export X=1\npython app.py</pre><h3>Next</h3>"
    )
    assert read_how_to_test(doc) == (("Run\ntwo commands, then look.", False), ("export X=1\npython app.py", False))


def fake_comment(monkeypatch: pytest.MonkeyPatch, comment: str | None) -> None:
    def fetch(repo: str, number: int) -> str | None:
        return comment

    monkeypatch.setattr(sandbox_card, "fetch_sandbox_comment", fetch)


class _State:
    def read_sandbox_card(self, repo: str, number: int) -> str | None:
        return build_card(repo, number, "Add export", DOC, None) if repo == "Org/app" else None


@pytest.fixture
def card_server(monkeypatch: pytest.MonkeyPatch) -> Generator[str]:
    fake_comment(monkeypatch, COMMENT)
    handler = type("TestHandler", (DashboardHandler,), {"state": _State()})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_card_is_never_cached_and_a_repo_without_sandboxes_is_a_404(card_server: str) -> None:
    with urllib.request.urlopen(f"{card_server}/reviews/Org/app/7/sandbox", timeout=5) as response:
        assert response.headers["Cache-Control"] == "no-store"
        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        assert PASSWORD in response.read().decode()
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"{card_server}/reviews/Org/other/7/sandbox", timeout=5)
    assert error.value.code == 404


def test_the_state_serves_the_card_only_for_a_listed_repo_and_a_known_pr_and_finds_the_doc_by_the_pr_row(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = bridge_env.connect()
    with transaction(conn):
        store_open_prs(conn, [make_pr(title="Add export")], 500)
    for key, value in bridge_env.env.items():
        monkeypatch.setenv(key, value)
    calls: list[str] = []

    def fetch(repo: str, number: int) -> str:
        calls.append(repo)
        return COMMENT

    monkeypatch.setattr(sandbox_card, "fetch_sandbox_comment", fetch)
    state = DashboardState(replace(CONFIG, sandbox_repos=("org/APP",)))
    page = state.read_sandbox_card("ORG/app", 7)
    assert page is not None and "<h1>Add export</h1>" in page and "Org/app" in page
    assert state.read_sandbox_card("Org/app", 8) is None
    assert DashboardState(CONFIG).read_sandbox_card("Org/app", 7) is None
    assert calls == ["Org/app"]


def test_only_a_pr_of_a_sandbox_repo_gets_the_link(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)
    assert ready_view(conn)[0]["sandbox_url"] is None
    import bridge.reviews as reviews

    prs = cast(
        list[dict[str, Any]],
        reviews.map_db_to_reviews(conn, replace(CONFIG, sandbox_repos=("org/APP",)), 200_000)["prs"],
    )
    assert prs[0]["sandbox_url"] == "/reviews/Org/app/7/sandbox"
