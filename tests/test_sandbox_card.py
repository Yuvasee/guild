import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import BridgeEnv
from test_reviews import CONFIG, make_pr, setup_pr

from bridge import sandbox_card
from bridge.db import connect, transaction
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


def test_links_and_addresses_in_the_steps_are_clickable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_comment(monkeypatch, COMMENT)
    doc = (
        "<h2>How to test</h2><p>Start at https://pr-7.sandbox.example.test. Then the steps.</p><ol>"
        '<li>Open <a href="https://pr-7.sandbox.example.test/api/docs?a=1&amp;b=2">/api/docs</a> \u2192 a page.</li>'
        '<li>See <a href="/p/guide">the <b>guide</b></a> (https://docs.example.test/x).</li>'
        '<li>Not <a href="javascript:alert(1)">this</a>, <a href="//evil.example.test">that</a>, '
        '<a href="shot.png">shot</a> or 1 &lt; 2.</li>'
        '<li>Off site <a href="/\\evil.example.test">one</a> <a href="/\t/evil.example.test">two</a>.</li>'
        "<li>Forged &#xE000;javascript:alert(1)&#xE001;click&#xE002;</li>"
        '<li>An arrow <a href="/p/in">in \u2192 a link</a>.</li></ol>'
    )
    page = build_card("Org/app", 7, "Add export", doc, "/d")
    new_tab = 'target="_blank" rel="noopener"'
    front = "https://pr-7.sandbox.example.test"
    assert f'<p>Start at <a href="{front}" {new_tab}>{front}</a>. Then the steps.</p>' in page
    assert f'Open <a href="{front}/api/docs?a=1&amp;b=2" {new_tab}>/api/docs</a> <span class="exp">' in page
    external = "https://docs.example.test/x"
    assert f'See <a href="/p/guide" {new_tab}>the guide</a> (<a href="{external}" {new_tab}>{external}</a>).' in page
    assert "<li>Not this, that, shot or 1 &lt; 2.</li>" in page
    assert "<li>Off site one two.</li>" in page
    assert "<li>Forged javascript:alert(1)click</li>" in page
    assert '<li>An arrow in <span class="exp">\u2192 a link.</span></li>' in page
    assert not re.search("[\ue000-\ue002]", page)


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


APP_URL = "https://pr-{number}.sandbox.example.test"
URL7 = "https://pr-7.sandbox.example.test"
CARD = "/reviews/Org/app/7/sandbox"


def read_sandbox_url(conn: Any, sandbox_repos: tuple[str, ...] = ("org/APP",), app_url: str = APP_URL) -> str | None:
    import bridge.review_queue as review_queue

    config = replace(CONFIG, sandbox_repos=sandbox_repos, sandbox_app_url=app_url)
    prs = cast(list[dict[str, Any]], review_queue.map_db_to_reviews(conn, config, 200_000)["prs"])
    return cast("str | None", prs[0]["sandbox_url"])


def open_db_of(conn: Any) -> Callable[[], AbstractContextManager[Any]]:
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    return lambda: closing(connect(Path(path)))


def start_probe(conn: Any, now: int, monkeypatch: pytest.MonkeyPatch) -> threading.Thread | None:
    monkeypatch.setattr(sandbox_card, "now_ms", lambda: now)
    config = replace(CONFIG, sandbox_repos=("org/APP",), sandbox_app_url=APP_URL)
    return sandbox_card.probe_sandboxes(conn, config, now, open_db_of(conn))


def probe(conn: Any, now: int, alive_now: bool, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def alive(url: str) -> bool:
        asked.append(url)
        return alive_now

    monkeypatch.setattr(sandbox_card, "is_sandbox_alive", alive)
    thread = start_probe(conn, now, monkeypatch)
    if thread:
        thread.join(5)
    return asked


def test_a_pr_has_no_link_before_its_sandbox_is_known_to_answer(tmp_path: Path) -> None:
    assert read_sandbox_url(setup_pr(tmp_path)) is None


def test_a_live_sandbox_shows_the_link_and_a_dead_one_hides_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = setup_pr(tmp_path)
    probe(conn, 1_000_000, True, monkeypatch)
    assert read_sandbox_url(conn) == CARD
    probe(conn, 1_000_000 + sandbox_card.SANDBOX_ALIVE_TTL_MS + 1, False, monkeypatch)
    assert read_sandbox_url(conn) is None


def test_a_live_sandbox_of_a_repo_without_sandboxes_shows_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = setup_pr(tmp_path)
    probe(conn, 1_000_000, True, monkeypatch)
    assert read_sandbox_url(conn, sandbox_repos=()) is None


def test_clearing_the_app_address_hides_a_link_stored_while_it_was_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = setup_pr(tmp_path)
    probe(conn, 1_000_000, True, monkeypatch)
    assert read_sandbox_url(conn, app_url="") is None


def test_a_second_round_is_skipped_while_one_runs_and_the_poll_does_not_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = setup_pr(tmp_path)
    release = threading.Event()
    asked: list[str] = []

    def slow(url: str) -> bool:
        asked.append(url)
        release.wait(5)
        return True

    monkeypatch.setattr(sandbox_card, "is_sandbox_alive", slow)
    first = start_probe(conn, 1_000_000, monkeypatch)
    assert first is not None and start_probe(conn, 1_000_001, monkeypatch) is None
    assert read_sandbox_url(conn) is None
    release.set()
    first.join(5)
    assert asked == [URL7] and read_sandbox_url(conn) == CARD


def test_each_answer_is_stored_as_it_arrives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = setup_pr(tmp_path)
    with transaction(conn):
        store_open_prs(conn, [make_pr(), make_pr(ref="pr:Org/app#8", number=8, head="dev/y", head_oid="b1")], 500)
    stored_when_asked: list[int] = []
    open_db = open_db_of(conn)

    def alive(url: str) -> bool:
        with open_db() as other:
            stored_when_asked.append(
                other.execute("SELECT count(*) FROM review_prs WHERE sandbox_alive IS NOT NULL").fetchone()[0]
            )
        return True

    monkeypatch.setattr(sandbox_card, "is_sandbox_alive", alive)
    thread = start_probe(conn, 1_000_000, monkeypatch)
    assert thread is not None
    thread.join(5)
    assert stored_when_asked == [0, 1]


def test_a_probe_that_times_out_is_recorded_as_dead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Hang(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(1)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hang)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(sandbox_card, "SANDBOX_PROBE_TIMEOUT_S", 0.2)
    conn = setup_pr(tmp_path)
    config = replace(
        CONFIG, sandbox_repos=("org/APP",), sandbox_app_url=f"http://127.0.0.1:{server.server_port}/{{number}}"
    )
    try:
        thread = sandbox_card.probe_sandboxes(conn, config, 1_000_000, open_db_of(conn))
        assert thread is not None
        thread.join(5)
    finally:
        server.shutdown()
        server.server_close()
    assert conn.execute("SELECT sandbox_alive, sandbox_checked_at FROM review_prs").fetchone()[0] == 0


def test_the_probe_does_not_ask_again_inside_its_lifetime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = setup_pr(tmp_path)
    ttl = sandbox_card.SANDBOX_ALIVE_TTL_MS
    assert probe(conn, 1_000_000, True, monkeypatch) == [URL7]
    assert probe(conn, 1_000_000 + ttl - 1, False, monkeypatch) == []
    assert read_sandbox_url(conn) == CARD
    assert probe(conn, 1_000_000 + ttl + 1, False, monkeypatch) == [URL7]


def test_nothing_is_probed_without_an_app_address_or_for_a_repo_without_sandboxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = setup_pr(tmp_path)

    def fail(url: str) -> bool:
        pytest.fail(url)

    monkeypatch.setattr(sandbox_card, "is_sandbox_alive", fail)
    open_db = open_db_of(conn)
    assert sandbox_card.probe_sandboxes(conn, replace(CONFIG, sandbox_repos=("org/APP",)), 1_000_000, open_db) is None
    assert sandbox_card.probe_sandboxes(conn, replace(CONFIG, sandbox_app_url=APP_URL), 1_000_000, open_db) is None


class _Answer(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/garbage":
            self.wfile.write(b"not http\r\n\r\n")
            return
        self.send_response(int(self.path.removeprefix("/")))
        if self.path == "/302":
            self.send_header("Location", "/404")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_a_sandbox_is_alive_for_an_answer_below_500_except_the_ingress_404() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert [sandbox_card.is_sandbox_alive(f"{base}/{code}") for code in (200, 401, 302, 404, 503)] == [
            True,
            True,
            True,
            False,
            False,
        ]
        assert not sandbox_card.is_sandbox_alive(f"{base}/garbage")
    finally:
        server.shutdown()
        server.server_close()
    assert not sandbox_card.is_sandbox_alive(base)


def test_each_answer_is_stamped_when_it_arrives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = setup_pr(tmp_path)

    def alive(url: str) -> bool:
        monkeypatch.setattr(sandbox_card, "now_ms", lambda: 1_234_567)
        return True

    monkeypatch.setattr(sandbox_card, "is_sandbox_alive", alive)
    thread = start_probe(conn, 1_000_000, monkeypatch)
    assert thread is not None
    thread.join(5)
    assert conn.execute("SELECT sandbox_checked_at FROM review_prs").fetchone()[0] == 1_234_567


def test_a_link_to_a_sandboxes_bare_front_page_becomes_its_card() -> None:
    config = replace(CONFIG, sandbox_repos=("org/app",), sandbox_app_url="https://pr-{number}.sandbox.example.test")
    card = "http://127.0.0.1:8765/reviews/org/app/12/sandbox"
    for bare in ("https://pr-12.sandbox.example.test", "https://PR-12.sandbox.example.test/"):
        assert sandbox_card.convert_app_link_to_card_link(bare, config) == card
    for kept in (
        card,
        "https://pr-12.sandbox.example.test/issues/7",
        "https://pr-12.sandbox.example.test/?tab=runs",
        "https://staging.example.test",
        "https://github.com/org/app/pull/12",
    ):
        assert sandbox_card.convert_app_link_to_card_link(kept, config) is None, kept
    bare = "https://pr-12.sandbox.example.test"
    for unset in (replace(config, sandbox_app_url=""), replace(config, sandbox_repos=())):
        assert sandbox_card.convert_app_link_to_card_link(bare, unset) is None
