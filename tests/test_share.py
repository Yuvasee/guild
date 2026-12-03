import http.client
import json
import re
import threading
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import BridgeEnv
from test_review_post import tool_use
from test_reviews import make_pr
from test_sandbox_card import COMMENT, PASSWORD, fake_comment

from bridge import serve, share
from bridge.config import load_config
from bridge.db import transaction
from bridge.doc_nav import convert_doc_to_viewable
from bridge.pages import add_page
from bridge.review_post import ANSWER_LOST, LINK_UNKNOWN, POSTED, POSTED_NO_LINK, SendOutcome, map_events_to_outcome
from bridge.reviews import store_open_prs
from bridge.serve import DashboardHandler, DashboardState
from bridge.share import SHARE_MAX_CHARS, SHARES_LOG, map_html_to_slack_text

PERSON_ID = "U01AAAA0001"
CHANNEL_ID = "C0123456789"
LINK = "https://example.slack.com/archives/D0123456789/p1"
PAGE = (
    "<html><head><title>Plan</title><style>p{}</style></head><body><h1>Plan</h1><p>We ship the export.</p>"
    '<ul><li>See <a href="https://github.com/Org/app/pull/7">the PR</a></li>'
    '<li><a href="http://127.0.0.1:8765/p/other/">other page</a></li></ul>'
    '<pre class="mermaid">graph LR; A-->B</pre><script>var x = 1;</script></body></html>'
)


class Server:
    def __init__(self, port: int, sent: list[dict[str, Any]]) -> None:
        self.port = port
        self.sent = sent

    def request(
        self, method: str, path: str, data: dict[str, object] | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, str]:
        own = f"127.0.0.1:{self.port}"
        trusted = {"X-Bridge": "1", "Origin": f"http://{own}", "Sec-Fetch-Site": "same-origin"}
        all_headers = {"Host": own, **(trusted if method == "POST" else {}), **(headers or {})}
        body = json.dumps(data).encode() if data is not None else None
        if body is not None:
            all_headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=all_headers)
        response = conn.getresponse()
        result = response.status, response.read().decode()
        conn.close()
        return result

    def share(self, page: str, to: str, note: str = "", digest: str | None = None, **headers: str) -> tuple[int, str]:
        """With the digest the share page shows, as the browser sends it."""
        if digest is None:
            shown = re.search(r'data-digest="([0-9a-f]+)"', self.request("GET", "/share?page=" + page)[1])
            digest = shown.group(1) if shown else ""
        return self.request("POST", "/api/share", {"page": page, "to": to, "note": note, "digest": digest}, headers)


def start_server(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch, **config: Any) -> Generator[Server]:
    for key, value in bridge_env.env.items():
        monkeypatch.setenv(key, value)
    sent: list[dict[str, Any]] = []

    def send_to_slack(
        _config: object, text: str, still_claimed: object = None, channel_id: str | None = None
    ) -> SendOutcome:
        sent.append({"channel": channel_id, "text": text})
        return SendOutcome(POSTED, LINK, None)

    monkeypatch.setattr(share, "send_to_slack", send_to_slack)
    settings: dict[str, Any] = {
        "review_mention_people": (("Ana", PERSON_ID),),
        "review_channel_id": CHANNEL_ID,
        "review_channel_name": "#reviews",
        "review_post_dry_run": False,
        "sandbox_repos": ("Org/app",),
        "user_alias": "owner",
    }
    state = DashboardState(replace(load_config(), **{**settings, **config}))
    httpd = serve.ThreadingHTTPServer(("127.0.0.1", 0), type("TestHandler", (DashboardHandler,), {"state": state}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield Server(int(httpd.server_address[1]), sent)
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def server(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch) -> Generator[Server]:
    yield from start_server(bridge_env, monkeypatch)


@pytest.fixture
def dry_run_server(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch) -> Generator[Server]:
    yield from start_server(bridge_env, monkeypatch, review_post_dry_run=True)


def add_plan_page(bridge_env: BridgeEnv, tmp_path: Path, html: str = PAGE, slug: str = "plan") -> None:
    source = tmp_path / slug
    source.mkdir()
    (source / "index.html").write_text(html)
    with transaction(conn := bridge_env.connect()):
        add_page(conn, slug, slug, str(source), None, False, "a", 1000)


def add_doc(monkeypatch: pytest.MonkeyPatch, doc: bytes) -> None:
    def read_doc(_: object, repo: str, number: int) -> bytes | None:
        return doc if (repo, number) == ("Org/app", 7) else None

    monkeypatch.setattr(serve, "read_registered_doc", read_doc)

    def serve_doc(*_: object) -> bytes:
        return convert_doc_to_viewable(doc)

    monkeypatch.setattr(serve, "map_doc_to_served", serve_doc)


def add_sandbox_pr(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch, comment: str = COMMENT) -> None:
    with transaction(conn := bridge_env.connect()):
        store_open_prs(conn, [make_pr(title="Add export")], 500)
    fake_comment(monkeypatch, comment)


def read_shares(bridge_env: BridgeEnv) -> list[dict[str, Any]]:
    log = Path(bridge_env.env["BRIDGE_STATE_DIR"]) / SHARES_LOG
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_the_text_keeps_links_off_this_machine_and_drops_scripts_diagrams_and_the_title() -> None:
    assert map_html_to_slack_text(PAGE) == (
        "**Plan**\nWe ship the export.\n- See [the PR](https://github.com/Org/app/pull/7)\n- other page"
    )


def test_a_pre_block_keeps_its_lines_and_spaces_in_a_code_fence() -> None:
    page = "<p>Run   it</p><pre>def f():\n    return  1\n</pre>"
    assert map_html_to_slack_text(page) == "Run it\n```\ndef f():\n    return  1\n```"


def test_a_link_to_this_machine_in_any_spelling_stays_plain_text() -> None:
    for href in ("http://[::1]:8765/p/x/", "http://user@localhost/p/x/", "http://LOCALHOST./p/x/", "http://0.0.0.0:1/"):
        assert map_html_to_slack_text(f'<a href="{href}">x</a>') == "x", href
    assert map_html_to_slack_text('<a href="javascript:alert(1)">x</a>') == "x"


def test_every_page_kind_links_to_its_share_page(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_plan_page(bridge_env, tmp_path)
    add_doc(monkeypatch, b"<html><body><h1>Doc</h1></body></html>")
    add_sandbox_pr(bridge_env, monkeypatch)

    for path in ("/p/plan/", "/reviews/Org/app/7/doc"):
        status, body = server.request("GET", path)
        assert status == 200 and "window.bridgeDownload=" in body, path
        assert 'share.href = "/share?page=" + encodeURIComponent(location.pathname)' in body, path
    status, card = server.request("GET", "/reviews/Org/app/7/sandbox")
    assert status == 200 and 'href="/share?page=/reviews/Org/app/7/sandbox">Share to Slack</a>' in card
    for path in ("/p/plan/", "/reviews/Org/app/7/doc", "/reviews/Org/app/7/sandbox"):
        status, picker = server.request("GET", "/share?page=" + path)
        assert status == 200 and 'id="share-form"' in picker and '<option value="Ana">Ana</option>' in picker, path
    assert server.request("GET", "/share?page=/p/nope/")[0] == 404
    assert server.request("GET", "/share?page=/etc/passwd")[0] == 404


def test_a_short_page_goes_out_as_one_message_to_the_person_picked_and_is_recorded(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)

    status, body = server.share("/p/plan/", "Ana", "Take a look, @Ana")

    assert (status, json.loads(body)) == (200, {"ok": True, "detail": f"Sent to Ana. {LINK}"})
    assert server.sent == [
        {"channel": PERSON_ID, "text": f"Take a look, <@{PERSON_ID}>\n\n" + map_html_to_slack_text(PAGE)}
    ]
    [entry] = read_shares(bridge_env)
    assert {k: entry[k] for k in ("by", "page", "to", "channel", "state", "link")} == {
        "by": "owner",
        "page": "/p/plan/",
        "to": "Ana",
        "channel": PERSON_ID,
        "state": POSTED,
        "link": LINK,
    }
    assert "text" not in entry


def test_the_share_page_keeps_the_cards_limits_since_it_shows_test_passwords(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_sandbox_pr(bridge_env, monkeypatch)
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.request("GET", "/share?page=/reviews/Org/app/7/sandbox", headers={"Host": f"127.0.0.1:{server.port}"})
    response = conn.getresponse()
    body = response.read().decode()
    conn.close()

    policy = response.getheader("Content-Security-Policy") or ""
    assert PASSWORD in body and response.getheader("Referrer-Policy") == "no-referrer"
    assert "frame-ancestors 'none'" in policy and "connect-src 'self'" in policy and "default-src 'none'" in policy


def test_a_send_that_went_out_changed_is_reported_and_a_second_send_meanwhile_is_refused(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_plan_page(bridge_env, tmp_path)
    started, release = threading.Event(), threading.Event()

    def send(_config: object, text: str, still_claimed: object = None, channel_id: str | None = None) -> SendOutcome:
        started.set()
        release.wait(10)
        return SendOutcome(POSTED, LINK, "the text or channel sent differs from what was asked")

    monkeypatch.setattr(share, "send_to_slack", send)
    first: list[tuple[int, str]] = []
    sender = threading.Thread(target=lambda: first.append(server.share("/p/plan/", "Ana")))
    sender.start()
    assert started.wait(10)
    second = server.share("/p/plan", "Ana")
    release.set()
    sender.join(10)

    assert second[0] == 409 and "already being sent to Ana" in json.loads(second[1])["detail"]
    assert json.loads(first[0][1])["detail"] == (
        f"Sent to Ana. {LINK} Check it: the text or channel sent differs from what was asked."
    )
    assert len(read_shares(bridge_env)) == 1


def test_a_send_whose_link_could_not_be_read_is_no_warning(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_plan_page(bridge_env, tmp_path)

    def send(_config: object, text: str, still_claimed: object = None, channel_id: str | None = None) -> SendOutcome:
        return SendOutcome(POSTED_NO_LINK, None, LINK_UNKNOWN)

    monkeypatch.setattr(share, "send_to_slack", send)

    assert json.loads(server.share("/p/plan/", "Ana")[1])["detail"] == "Sent to Ana. Its link could not be read."


def test_a_send_the_tool_never_answered_is_reported_as_not_known(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_plan_page(bridge_env, tmp_path)

    def send(_config: object, text: str, still_claimed: object = None, channel_id: str | None = None) -> SendOutcome:
        return map_events_to_outcome(tool_use(channel=channel_id or "", text=text), channel_id or "", text)

    monkeypatch.setattr(share, "send_to_slack", send)

    status, body = server.share("/p/plan/", "Ana")

    assert status == 200 and json.loads(body) == {
        "ok": True,
        "detail": f"Not known whether it was sent to Ana: {ANSWER_LOST}. Check Slack before sending again.",
    }
    assert read_shares(bridge_env)[0]["state"] == POSTED_NO_LINK


def test_the_review_channel_and_a_typed_channel_are_recipients_and_anything_else_is_refused(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)

    assert server.share("/p/plan/", "#reviews")[0] == 200
    assert server.share("/p/plan/", "#general")[0] == 200
    assert server.share("/p/plan/", "C0123456780")[0] == 200
    status, body = server.share("/p/plan/", "Bob Smith")

    assert [sent["channel"] for sent in server.sent] == [CHANNEL_ID, "#general", "C0123456780"]
    assert status == 409 and "not someone in the picker" in json.loads(body)["detail"]


def test_a_long_page_is_refused_until_sending_it_as_a_file_is_built(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, "<p>" + "word " * (SHARE_MAX_CHARS // 4) + "</p>")

    picker = server.request("GET", "/share?page=/p/plan/")[1]
    status, body = server.share("/p/plan/", "Ana")

    assert "This page is not shared" in picker and 'id="share-form"' not in picker
    assert status == 409 and "sending it as a file is not built yet" in json.loads(body)["detail"]
    assert server.sent == [] and read_shares(bridge_env) == []


def test_the_size_limit_counts_the_message_as_sent_with_its_escaping_and_note(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, "<p>" + "&amp; " * 1900 + "</p>")
    add_plan_page(bridge_env, tmp_path, "<p>" + "word " * 780 + "</p>", slug="short")

    picker = server.request("GET", "/share?page=/p/plan/")[1]
    status, body = server.share("/p/plan/", "Ana")
    note_status, note_body = server.share("/p/short/", "Ana", "n" * 300)

    assert "This page is not shared" in picker and "the message is 11,399 characters as sent" in picker
    assert status == note_status == 409 and server.sent == []
    assert "sending it as a file is not built yet" in json.loads(body)["detail"]
    assert "the message is 4,201 characters as sent" in json.loads(note_body)["detail"]


def test_a_page_or_note_holding_a_secret_is_refused_without_naming_it(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_" + "a1B2" * 9
    add_doc(monkeypatch, f"<h1>Doc</h1><p>Set up</p><p>export GH_TOKEN={token}</p>".encode())
    add_plan_page(bridge_env, tmp_path)

    picker = server.request("GET", "/share?page=/reviews/Org/app/7/doc")[1]
    doc_status, doc_body = server.share("/reviews/Org/app/7/doc", "Ana")
    note_status, note_body = server.share("/p/plan/", "Ana", "the key is api_key=abc123")

    assert "line 3: what looks like an API token" in picker and 'id="share-form"' not in picker
    assert doc_status == note_status == 409
    assert "a page with a secret is never shared" in json.loads(doc_body)["detail"]
    assert "a password, secret or key after its label" in json.loads(note_body)["detail"]
    assert token not in picker + doc_body and "abc123" not in note_body
    assert server.sent == []


def test_a_secret_wrapped_over_two_lines_is_refused_too(bridge_env: BridgeEnv, server: Server, tmp_path: Path) -> None:
    add_plan_page(bridge_env, tmp_path, "<p>The key is</p><p>ghp_" + "a1B2" * 4 + "</p><p>" + "c3D4" * 5 + "</p>")
    add_plan_page(bridge_env, tmp_path, "<p>Admin password:</p><p>hunter22</p>", slug="label")

    token_status, token_body = server.share("/p/plan/", "Ana")
    label_status, label_body = server.share("/p/label/", "Ana")

    assert token_status == label_status == 409 and server.sent == []
    assert "lines 2 and 3 read together: what looks like an API token" in json.loads(token_body)["detail"]
    assert "a password, secret or key after its label" in json.loads(label_body)["detail"]


def test_a_secret_split_by_blank_lines_or_in_a_links_login_is_refused(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, "<pre>Admin password:\n\n\nhunter22</pre>")
    add_plan_page(
        bridge_env, tmp_path, '<p>Clone <a href="https://deploy:hunter22@git.example.test/app">it</a></p>', "link"
    )

    blank_status, blank_body = server.share("/p/plan/", "Ana")
    link_status, link_body = server.share("/p/link/", "Ana")

    assert blank_status == link_status == 409 and server.sent == []
    assert (
        "read together: what looks like a password, secret or key after its label" in json.loads(blank_body)["detail"]
    )
    assert "what looks like a login in a link" in json.loads(link_body)["detail"]
    assert "hunter22" not in blank_body + link_body


def test_text_that_reads_as_slack_markup_goes_out_escaped_and_code_and_the_note_as_written(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    page = "<p>Ping &lt;!channel&gt; &amp; &lt;@U01BBBB0002&gt;</p><pre>make &amp;&amp; ./run &lt; in.txt</pre>"
    add_plan_page(bridge_env, tmp_path, page)

    picker = server.request("GET", "/share?page=/p/plan/")[1]
    status, _ = server.share("/p/plan/", "Ana", "<@U01CCCC0003> have a look")

    assert status == 200 and server.sent[0]["text"] == (
        "<@U01CCCC0003> have a look\n\nPing &lt;!channel&gt; &amp; &lt;@U01BBBB0002&gt;\n"
        "```\nmake && ./run < in.txt\n```"
    )
    assert "Ping &lt;!channel&gt; &amp; &lt;@U01BBBB0002&gt;\n```\nmake &amp;&amp; ./run &lt; in.txt" in picker


def test_a_page_that_changed_after_its_share_page_opened_is_not_sent(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)
    shown = server.request("GET", "/share?page=/p/plan/")[1]
    (tmp_path / "plan" / "index.html").write_text("<p>Rewritten after the preview.</p>")

    status, body = server.share("/p/plan/", "Ana", digest=re.findall(r'data-digest="([0-9a-f]+)"', shown)[0])

    assert status == 409 and "the page changed since this share page opened" in json.loads(body)["detail"]
    assert server.sent == []


def test_a_send_whose_log_line_cannot_be_written_still_says_it_was_sent(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)
    (Path(bridge_env.env["BRIDGE_STATE_DIR"]) / SHARES_LOG).mkdir(parents=True)

    status, body = server.share("/p/plan/", "Ana")

    assert status == 200 and len(server.sent) == 1
    assert json.loads(body)["detail"] == f"Sent to Ana. {LINK} It is not in {SHARES_LOG}: IsADirectoryError."


def test_a_pr_sandbox_card_goes_out_with_its_test_logins(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_sandbox_pr(bridge_env, monkeypatch, COMMENT.replace("fake-pass-beta", "Zx9" * 15))

    status, _ = server.share("/reviews/Org/app/7/sandbox", "Ana")

    [sent] = server.sent
    assert status == 200 and sent["channel"] == PERSON_ID
    assert f"Admin: `admin@example.test` / `{PASSWORD}`" in sent["text"]
    assert "Sandbox: https://pr-7.sandbox.example.test" in sent["text"]
    assert "https://github.com/Org/app/pull/7" in sent["text"] and "/reviews/" not in sent["text"]


def test_a_pr_sandbox_card_with_an_image_digest_and_a_password_with_an_ampersand_goes_out_as_written(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = "registry.example.test/app@sha256:" + "0f" * 32
    password = "Zx9" * 15 + "&"
    comment = COMMENT.replace("registry.example.test/app:abc123", image).replace("fake-pass-beta", password)
    add_sandbox_pr(bridge_env, monkeypatch, comment)

    status, _ = server.share("/reviews/Org/app/7/sandbox", "Ana")

    [sent] = server.sent
    assert status == 200 and f"Image: `{image}`" in sent["text"]
    assert f"`{password}`" in sent["text"]


def test_logins_of_a_sandbox_outside_a_pr_namespace_are_never_shared(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_sandbox_pr(bridge_env, monkeypatch, COMMENT.replace("`pr-7`", "`staging`"))

    picker = server.request("GET", "/share?page=/reviews/Org/app/7/sandbox")[1]
    status, body = server.share("/reviews/Org/app/7/sandbox", "Ana")

    assert "namespace is staging" in picker and 'id="share-form"' not in picker
    assert status == 409 and "only from a pr-<number> sandbox" in json.loads(body)["detail"]
    assert server.sent == []


def test_a_share_needs_the_dashboards_own_trusted_request(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)

    assert server.share("/p/plan/", "Ana", **{"X-Bridge": ""})[0] == 403
    assert server.share("/p/plan/", "Ana", Origin="null")[0] == 403
    assert server.share("/p/plan/", "Ana", **{"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert server.share("/p/plan/", "Ana", Host="evil.example")[0] == 403
    assert server.sent == [] and read_shares(bridge_env) == []


def test_with_dry_run_on_the_share_is_recorded_and_not_sent(
    bridge_env: BridgeEnv, dry_run_server: Server, tmp_path: Path
) -> None:
    dry = dry_run_server
    add_plan_page(bridge_env, tmp_path)

    status, body = dry.share("/p/plan/", "Ana")

    assert status == 200 and "it was only logged" in json.loads(body)["detail"]
    assert dry.sent == [] and [entry["state"] for entry in read_shares(bridge_env)] == ["dry-run"]
