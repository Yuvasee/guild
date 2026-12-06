import base64
import http.client
import json
import re
import shutil
import subprocess
import threading
from collections.abc import Generator
from dataclasses import replace
from html import escape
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
from bridge.doc_nav import convert_doc_to_viewable, convert_page_to_styled
from bridge.pages import add_page
from bridge.review_post import (
    ANSWER_LOST,
    LINK_UNKNOWN,
    NO_ANSWER,
    POSTED,
    POSTED_NO_LINK,
    SEND_TOOL,
    SendOutcome,
    map_events_to_outcome,
    read_tool_answer,
)
from bridge.reviews import store_open_prs
from bridge.send_gate import decide_call, map_call_to_digest
from bridge.serve import DashboardHandler, DashboardState
from bridge.share import (
    COMPLETE_UPLOAD_TOOL,
    SHARE_MAX_CHARS,
    SHARES_LOG,
    UPLOAD_URL_TOOL,
    SharedPage,
    build_share_message,
    map_html_to_slack_text,
)

PERSON_ID = "U01AAAA0001"
CHANNEL_ID = "C0123456789"
LINK = "https://example.slack.com/archives/D0123456789/p1"
UPLOAD_URL = "https://files.slack.com/upload/v1/CwABAAAAXgo?x=1&y=2"
FILE_ID = "F0ABCDEF123"
FILE_LINK = f"https://example.slack.com/files/U01AAAA0001/{FILE_ID}/plan.html"
LONG_PAGE = "<h1>Plan</h1><p>" + "word " * (SHARE_MAX_CHARS // 4) + "</p>"
PAGE = (
    "<html><head><title>Plan</title><style>p{}</style></head><body><h1>Plan</h1><p>We ship the export.</p>"
    '<ul><li>See <a href="https://github.com/Org/app/pull/7">the PR</a></li>'
    '<li><a href="http://127.0.0.1:8765/p/other/">other page</a></li></ul>'
    '<pre class="mermaid">graph LR; A-->B</pre><script>var x = 1;</script></body></html>'
)


class FakeSlack:
    """The connector as the sender's runs reach it, and Slack's upload address: no test leaves this machine."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.uploads: list[tuple[str, bytes, dict[str, str]]] = []
        self.answers: dict[str, tuple[str, bool] | None] = {
            UPLOAD_URL_TOOL: (json.dumps({"upload_url": UPLOAD_URL, "file_id": FILE_ID}).replace("/", "\\/"), False),
            SEND_TOOL: (f"Message sent: {LINK}", False),
            COMPLETE_UPLOAD_TOOL: (f"Shared: {FILE_LINK}", False),
        }
        self.upload_status = 200

    def run(self, tool: str, tool_input: dict[str, object], *_: object) -> str:
        self.calls.append((tool, tool_input))
        answer = self.answers[tool]
        events: list[dict[str, Any]] = [
            {"message": {"content": [{"type": "tool_use", "id": "t1", "name": tool, "input": tool_input}]}}
        ]
        if answer is not None:
            result = {"type": "tool_result", "tool_use_id": "t1", "content": answer[0], "is_error": answer[1]}
            events.append({"message": {"content": [result]}})
        return "\n".join(json.dumps(event) for event in events)

    def urlopen(self, request: Any, timeout: float) -> Any:
        if self.upload_status < 0:
            raise OSError("connection reset")
        self.uploads.append((request.full_url, request.data, dict(request.header_items())))
        status = self.upload_status

        class Response:
            def __enter__(self) -> "Response":
                self.status = status
                return self

            def __exit__(self, *_: object) -> None:
                pass

        return Response()


class Server:
    def __init__(self, port: int, sent: list[dict[str, Any]], slack: FakeSlack) -> None:
        self.port = port
        self.sent = sent
        self.slack = slack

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

    def share(
        self,
        page: str,
        to: str,
        note: str = "",
        digest: str | None = None,
        long_tokens: str = "",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """With the digest the share page shows, as the browser sends it."""
        if digest is None:
            shown = re.search(r'data-digest="([0-9a-f]+)"', self.request("GET", "/share?page=" + page)[1])
            digest = shown.group(1) if shown else ""
        body: dict[str, object] = {"page": page, "to": to, "note": note, "digest": digest, "long_tokens": long_tokens}
        return self.request("POST", "/api/share", body, headers or {})

    def preview(self, page: str, to: str = "", note: str = "", long_tokens: str = "") -> dict[str, Any]:
        body: dict[str, object] = {"page": page, "to": to, "note": note, "long_tokens": long_tokens}
        return json.loads(self.request("POST", "/api/share/preview", body)[1])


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
    slack = FakeSlack()
    monkeypatch.setattr(share, "run_approved_call", slack.run)
    monkeypatch.setattr(share.urllib.request, "urlopen", slack.urlopen)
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
    yield Server(int(httpd.server_address[1]), sent, slack)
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


def download(server: Server, page: str = "/p/plan/") -> bytes:
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.request("GET", page.rstrip("/") + "/download", headers={"Host": f"127.0.0.1:{server.port}"})
    data = conn.getresponse().read()
    conn.close()
    return data


def test_a_long_page_goes_to_a_person_as_its_file_after_a_message_that_opens_the_direct_message(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, LONG_PAGE)
    data = download(server)

    status, body = server.share("/p/plan/", "Ana", "For you, @Ana")

    assert (status, json.loads(body)) == (200, {"ok": True, "detail": f"Sent to Ana. {FILE_LINK}"})
    assert server.slack.calls == [
        (UPLOAD_URL_TOOL, {"filename": "plan.html", "content_length": len(data)}),
        (SEND_TOOL, {"channel_id": PERSON_ID, "message": f"For you, <@{PERSON_ID}>"}),
        (COMPLETE_UPLOAD_TOOL, {"file_id": FILE_ID, "channel_id": "D0123456789"}),
    ]
    [(url, sent_bytes, headers)] = server.slack.uploads
    assert (url, sent_bytes) == (UPLOAD_URL.replace("\\/", "/"), data) and b"word word" in data
    assert headers["Content-length"] == str(len(data)) and headers["Content-type"].startswith("text/html")
    assert server.sent == []
    [entry] = read_shares(bridge_env)
    assert (entry["channel"], entry["state"], entry["link"]) == (PERSON_ID, POSTED, FILE_LINK)


def test_a_review_doc_goes_out_as_the_file_its_download_gives(
    bridge_env: BridgeEnv, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_doc(monkeypatch, LONG_PAGE.encode())
    data = download(server, "/reviews/Org/app/7/doc")

    status, _ = server.share("/reviews/Org/app/7/doc", CHANNEL_ID, "The export doc")

    assert status == 200 and b"word word" in data
    assert server.slack.calls[0] == (UPLOAD_URL_TOOL, {"filename": "Org-app-7.html", "content_length": len(data)})
    assert server.slack.uploads[0][1] == data
    assert server.slack.calls[-1][1] == {
        "file_id": FILE_ID,
        "channel_id": CHANNEL_ID,
        "initial_comment": "The export doc",
    }


def test_a_long_page_goes_to_a_channel_as_its_file_with_the_note_as_its_message_and_without_one_its_name(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, LONG_PAGE)

    noted = server.share("/p/plan/", "#reviews", "Worth a read")
    plain = server.share("/p/plan/", CHANNEL_ID)
    by_name = server.share("/p/plan/", "#general")

    assert noted[0] == plain[0] == 200
    shared = [call for tool, call in server.slack.calls if tool == COMPLETE_UPLOAD_TOOL]
    assert shared == [
        {"file_id": FILE_ID, "channel_id": CHANNEL_ID, "initial_comment": "Worth a read"},
        {"file_id": FILE_ID, "channel_id": CHANNEL_ID, "initial_comment": "plan.html"},
    ]
    assert SEND_TOOL not in [tool for tool, _ in server.slack.calls]
    assert by_name[0] == 409 and "a file goes to a channel by its id" in json.loads(by_name[1])["detail"]


@pytest.mark.parametrize(
    ("broken", "step", "said"),
    [
        (UPLOAD_URL_TOOL, "step 1 of 4, get an upload address: the tool returned an error: no uploads", None),
        ("upload", "step 2 of 4, upload the file: Slack answered HTTP 500", None),
        ("upload-lost", "step 2 of 4, upload the file: OSError: connection reset", None),
        (SEND_TOOL, "step 3 of 4, send the message: the tool returned an error: no uploads", None),
        (COMPLETE_UPLOAD_TOOL, "step 4 of 4, share the file: the tool returned an error: no uploads", "went out"),
    ],
)
def test_a_step_that_fails_stops_the_rest_and_says_which(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, broken: str, step: str, said: str | None
) -> None:
    add_plan_page(bridge_env, tmp_path, LONG_PAGE)
    if broken == "upload":
        server.slack.upload_status = 500
    elif broken == "upload-lost":
        server.slack.upload_status = -1
    else:
        server.slack.answers[broken] = ("no uploads", True)

    status, body = server.share("/p/plan/", "Ana")

    detail = json.loads(body)["detail"]
    assert status == 409 and detail.startswith(step), detail
    assert ("The message went out; the file did not." in detail) == (said is not None)
    calls = [tool for tool, _ in server.slack.calls]
    order = [UPLOAD_URL_TOOL, SEND_TOOL, COMPLETE_UPLOAD_TOOL]
    stopped_at = order.index(broken) + 1 if broken in order else 1
    assert calls == order[:stopped_at], "nothing after the failed step, and no second try"
    assert read_shares(bridge_env)[0]["state"] == "failed"


def test_a_share_whose_last_step_got_no_answer_is_reported_as_not_known(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, LONG_PAGE)
    server.slack.answers[COMPLETE_UPLOAD_TOOL] = None

    status, body = server.share("/p/plan/", CHANNEL_ID)

    assert status == 200 and json.loads(body)["detail"].startswith("Not known whether it was sent")


def test_the_preview_shows_what_goes_out_with_the_note_and_its_mentions(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)
    add_plan_page(bridge_env, tmp_path, LONG_PAGE, slug="long")
    size = len(download(server, "/p/long/"))

    short = server.preview("/p/plan/", "Ana", "Look, @Ana")
    to_person = server.preview("/p/long/", "Ana", "Look, @Ana")
    to_channel = server.preview("/p/long/", "#reviews")
    picker = server.request("GET", "/share?page=/p/long/")[1]

    assert short["ok"] and "One message:" in short["html"]
    assert escape(build_share_message(f"Look, <@{PERSON_ID}>", map_html_to_slack_text(PAGE))) in short["html"]
    assert to_person["ok"] and f"<b>long.html</b>, {size / 1024:,.0f} KB" in to_person["html"]
    assert escape(f"Look, <@{PERSON_ID}>") in to_person["html"] and "same direct message" in to_person["html"]
    assert to_channel["ok"] and "The file goes with this message" in to_channel["html"]
    assert '<div class="share-preview">long.html</div>' in to_channel["html"]
    assert 'id="share-form"' in picker and "goes as a file" in picker


def test_the_gate_lets_through_only_the_approved_file_and_recipient_once(tmp_path: Path) -> None:
    once = str(tmp_path / "sent")
    approved = {"file_id": FILE_ID, "channel_id": CHANNEL_ID, "initial_comment": "Worth a read"}
    digest = map_call_to_digest(COMPLETE_UPLOAD_TOOL, approved)
    upload = map_call_to_digest(UPLOAD_URL_TOOL, {"filename": "plan.html", "content_length": 10})

    def decide(tool: str, tool_input: object, approved_digest: str = digest) -> str:
        return decide_call(tool, tool_input, approved_digest, once)[0]

    assert decide(COMPLETE_UPLOAD_TOOL, {**approved, "file_id": "F0OTHER0001"}) == "deny"
    assert decide(COMPLETE_UPLOAD_TOOL, {**approved, "channel_id": "C0123456780"}) == "deny"
    assert decide(COMPLETE_UPLOAD_TOOL, {**approved, "initial_comment": "other"}) == "deny"
    assert decide(SEND_TOOL, approved) == "deny"
    assert decide(UPLOAD_URL_TOOL, {"filename": "plan.html", "content_length": 11}, upload) == "deny"
    assert decide(COMPLETE_UPLOAD_TOOL, approved) == "allow"
    assert decide(COMPLETE_UPLOAD_TOOL, approved) == "deny"


def test_the_switch_to_a_file_counts_the_message_as_sent_with_its_escaping_and_note(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, "<p>" + "word " * 780 + "</p>", slug="short")
    add_plan_page(bridge_env, tmp_path, "<p>" + "&amp; " * 780 + "</p>", slug="escaped")

    plain = server.preview("/p/short/", "Ana")
    noted = server.preview("/p/short/", "Ana", "n" * 300)
    escaped = server.preview("/p/escaped/", "Ana")

    assert "One message:" in plain["html"]
    assert "goes as a file" in noted["html"] and "goes as a file" in escaped["html"]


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
    assert escape("Ping &lt;!channel&gt; &amp; &lt;@U01BBBB0002&gt;\n```\nmake && ./run < in.txt") in picker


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

    assert server.share("/p/plan/", "Ana", headers={"X-Bridge": ""})[0] == 403
    assert server.share("/p/plan/", "Ana", headers={"Origin": "null"})[0] == 403
    assert server.share("/p/plan/", "Ana", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert server.share("/p/plan/", "Ana", headers={"Host": "evil.example"})[0] == 403
    assert server.sent == [] and read_shares(bridge_env) == []


def test_with_dry_run_on_the_share_is_recorded_and_not_sent(
    bridge_env: BridgeEnv, dry_run_server: Server, tmp_path: Path
) -> None:
    dry = dry_run_server
    add_plan_page(bridge_env, tmp_path)

    status, body = dry.share("/p/plan/", "Ana")

    assert status == 200 and "it was only logged" in json.loads(body)["detail"]
    assert dry.sent == [] and [entry["state"] for entry in read_shares(bridge_env)] == ["dry-run"]


HIDDEN_TOKEN = "ghp_" + "a1B2" * 9
# Each puts the token in the file but not in the page's text as a plain token, besides the escaped and split ones.
TOKEN_PLACES: dict[str, tuple[str, dict[str, str]]] = {
    "script": (f"<script>const key = '{HIDDEN_TOKEN}';</script>", {}),
    "comment": (f"<!-- {HIDDEN_TOKEN} -->", {}),
    "attribute": (f'<div data-key="{HIDDEN_TOKEN}"></div>', {}),
    "escaped attribute": (f'<div data-key="{HIDDEN_TOKEN.replace("_", "&#95;")}"></div>', {}),
    "after an unquoted image data url": (f"<img src=data:image/png;base64,aGVsbG8=><!--{HIDDEN_TOKEN}-->", {}),
    "script that names bridge's mark in a value": (
        f'<script title="data-bridge-added=x">const key = "{HIDDEN_TOKEN}";</script>',
        {},
    ),
    "escaped text": ("<p>" + HIDDEN_TOKEN.replace("_", "&#95;") + "</p>", {}),
    "split text": ("<p>ghp_" + "<span>a1B2</span>" * 9 + "</p>", {}),
    "text data url": (f'<a href="data:text/plain,{HIDDEN_TOKEN}">key</a>', {}),
    "base64 data url": (
        f'<script src="data:text/javascript;base64,{base64.b64encode(HIDDEN_TOKEN.encode()).decode()}"></script>',
        {},
    ),
    "folder script": ('<script src="app.js"></script>', {"app.js": f"const key = '{HIDDEN_TOKEN}';"}),
    "unknown file type": ('<script src="app.cjs"></script>', {"app.cjs": f"const key = '{HIDDEN_TOKEN}';"}),
    "big script": ('<script src="big.js"></script>', {"big.js": "//" + "x" * 3_000_000 + f"\n'{HIDDEN_TOKEN}'"}),
    "stylesheet": ('<link rel="stylesheet" href="look.css">', {"look.css": f"/* {HIDDEN_TOKEN} */"}),
}


@pytest.mark.parametrize("where", list(TOKEN_PLACES))
def test_a_long_page_with_a_secret_anywhere_in_its_file_is_not_sent(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, where: str
) -> None:
    hidden, files = TOKEN_PLACES[where]
    add_plan_page(bridge_env, tmp_path, LONG_PAGE + hidden)
    for name, content in files.items():
        (tmp_path / "plan" / name).write_text(content)

    preview = server.preview("/p/plan/", CHANNEL_ID)
    status, body = server.share("/p/plan/", CHANNEL_ID)

    assert not preview["ok"] and "a page with a secret is never shared" in preview["html"]
    assert status == 409 and "a page with a secret is never shared" in json.loads(body)["detail"]
    assert HIDDEN_TOKEN not in preview["html"] + body
    assert server.slack.calls == []


def test_a_long_page_as_bridge_registers_it_with_an_image_goes_as_a_file(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    image = base64.b64encode(bytes(range(256)) * 40).decode()
    styled = convert_page_to_styled(f'<html><body>{LONG_PAGE}<img src="data:image/png;base64,{image}"></body></html>')
    assert styled is not None
    add_plan_page(bridge_env, tmp_path, styled)

    preview = server.preview("/p/plan/", CHANNEL_ID)

    assert preview["ok"], preview["html"]
    assert "goes as a file" in preview["html"]


def test_a_call_the_gate_refused_before_the_one_that_went_through_does_not_hide_its_answer() -> None:
    def event(block: dict[str, object]) -> str:
        return json.dumps({"message": {"content": [block]}})

    use: dict[str, object] = {"type": "tool_use", "name": COMPLETE_UPLOAD_TOOL, "input": {}}
    stdout = "\n".join(
        [
            event({**use, "id": "t1"}),
            event({"type": "tool_result", "tool_use_id": "t1", "content": "denied by the gate", "is_error": True}),
            event({**use, "id": "t2"}),
            event({"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": FILE_LINK}]}),
        ]
    )
    refused_only = "\n".join(stdout.splitlines()[:2])
    unanswered = "\n".join(stdout.splitlines()[:3])

    assert read_tool_answer(stdout, COMPLETE_UPLOAD_TOOL) == (FILE_LINK, None)
    assert read_tool_answer(refused_only, COMPLETE_UPLOAD_TOOL) == (
        None,
        "the tool returned an error: denied by the gate",
    )
    assert read_tool_answer(unanswered, COMPLETE_UPLOAD_TOOL) == (None, NO_ANSWER)


SHARE_PAGE_STAGE = """
const listeners = {};
const button = { disabled: false };
const field = (name) => ({ value: name === "to" ? "Ana" : "", addEventListener: (t, f) => (listeners[name] = f) });
const overrideLabel = { hidden: true };
const sent = [];
const shareForm = {
  dataset: { page: "/p/plan/", digest: "d", longTokens: "" }, to: field("to"), channel: field("channel"),
  note: field("note"), override: { ...field("override"), checked: false },
  querySelector: (selector) => (selector === "button" ? button : overrideLabel),
  addEventListener: (type, f) => (listeners[type] = f),
};
const plan = { innerHTML: "" };
const shown = { "share-form": shareForm, "share-result": { textContent: "" }, "share-plan": plan };
globalThis.document = { getElementById: (id) => shown[id] };
const pending = [];
globalThis.fetch = (url, options) => new Promise((resolve) => {
  sent.push(JSON.parse(options.body));
  pending.push({ url, resolve });
});
globalThis.setTimeout = (f) => { f(); return 0; };
globalThis.clearTimeout = () => {};
const answer = (body) => ({ json: async () => body });
const tick = () => new Promise((resolve) => setImmediate(resolve));
SCRIPT
"""

A_PREVIEW_AFTER_A_SEND = """
listeners.note();
const preview = pending.shift();
listeners.submit({ preventDefault() {} });
const send = pending.shift();
send.resolve(answer({ ok: true, detail: "Sent to Ana." }));
await tick();
preview.resolve(answer({ ok: true, html: "<p>One message:</p>" }));
await tick(); await tick();
if (!button.disabled) throw new Error("a preview answered after the send turned Send back on");
if (plan.innerHTML !== "<p>One message:</p>") throw new Error("the preview did not show");
"""

A_PREVIEW_OF_AN_EARLIER_FORM = """
listeners.note();
const earlier = pending.shift();
const timers = [];
globalThis.setTimeout = (f) => { timers.push(f); return 0; };
listeners.note();
earlier.resolve(answer({ ok: true, html: "<p>One message:</p>" }));
await tick(); await tick();
if (!button.disabled) throw new Error("a preview of the form before the edit turned Send on");
if (plan.innerHTML) throw new Error("a preview of the form before the edit showed");
timers.shift()();
pending.shift().resolve(answer({ ok: true, html: "<p>It goes as a file</p>" }));
await tick(); await tick();
if (button.disabled || plan.innerHTML !== "<p>It goes as a file</p>") throw new Error("no edit preview");
"""

A_TICK_OVERRIDES_THE_HITS_THE_PREVIEW_LISTED = """
listeners.note();
pending.shift().resolve(answer({ ok: false, html: "<p>2 long runs</p>", long_tokens: "d2" }));
await tick(); await tick();
if (overrideLabel.hidden || !button.disabled) throw new Error("the box did not show, or Send came on");
shareForm.override.checked = true;
listeners.override();
if (sent.at(-1).long_tokens !== "d2") throw new Error("the tick did not send the runs the preview listed");
pending.shift().resolve(answer({ ok: true, html: "<p>overridden</p>", long_tokens: "d2" }));
await tick(); await tick();
if (button.disabled || !shareForm.override.checked) throw new Error("the override did not turn Send on");
listeners.note();
pending.shift().resolve(answer({ ok: false, html: "<p>another run</p>", long_tokens: "d3" }));
await tick(); await tick();
if (shareForm.override.checked || !button.disabled) throw new Error("other runs kept the tick");
"""

AN_EDIT_BEFORE_ITS_PREVIEW = """
listeners.note();
if (!button.disabled) throw new Error("Send stayed on before the preview of the edit answered");
pending.shift().resolve(answer({ ok: true, html: "<p>It goes as a file</p>" }));
await tick(); await tick();
if (button.disabled) throw new Error("Send stayed off after the preview answered");
listeners.note();
pending.shift().resolve(Promise.reject(new Error("offline")));
await tick(); await tick();
if (!button.disabled) throw new Error("Send came on though the preview did not load");
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the share page's script")
@pytest.mark.parametrize(
    "steps",
    [
        A_PREVIEW_AFTER_A_SEND,
        AN_EDIT_BEFORE_ITS_PREVIEW,
        A_PREVIEW_OF_AN_EARLIER_FORM,
        A_TICK_OVERRIDES_THE_HITS_THE_PREVIEW_LISTED,
    ],
    ids=["late preview", "edit", "earlier form", "override"],
)
def test_send_is_on_only_when_the_preview_shows_the_form_as_it_is_and_nothing_was_sent(
    tmp_path: Path, steps: str
) -> None:
    path = tmp_path / "share.js"
    run = "(async () => {" + steps + "})().catch((error) => { console.error(error.message); process.exit(1); });"
    path.write_text(SHARE_PAGE_STAGE.replace("SCRIPT", share.SHARE_PAGE_SCRIPT) + run)
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr


PATH_RUNS = ["services/scoring/conversations/handlers/rules/engine", "web/apps/frontend/src/components/ScoringPanel"]


@pytest.mark.parametrize("long", [False, True], ids=["message", "file"])
def test_the_owner_overrides_a_refusal_made_only_of_long_tokens_after_seeing_each_in_context(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, long: bool
) -> None:
    runs = "".join(f"<p>See {run}.py</p>" for run in PATH_RUNS)
    add_plan_page(bridge_env, tmp_path, (LONG_PAGE if long else "<p>Plan</p>") + runs)

    page = server.request("GET", "/share?page=/p/plan/")[1]
    refused = server.preview("/p/plan/", CHANNEL_ID)
    digest = refused["long_tokens"]
    wrong = server.preview("/p/plan/", CHANNEL_ID, long_tokens="0" * 64)
    status, _ = server.share("/p/plan/", CHANNEL_ID)
    overridden = server.preview("/p/plan/", CHANNEL_ID, long_tokens=digest)
    sent_status, _ = server.share("/p/plan/", CHANNEL_ID, long_tokens=digest)

    assert f'data-long-tokens="{digest}"' in page and "These are file paths or links, not secrets" in page
    assert not refused["ok"] and re.fullmatch("[0-9a-f]{64}", digest)
    shown = refused["html"].replace("<b>", "").replace("</b>", "")
    assert "…See " + PATH_RUNS[0][:6] + "…" + PATH_RUNS[0][-4:] + ".py" in shown
    assert all(run not in refused["html"] for run in PATH_RUNS)
    assert not wrong["ok"] and status == 409
    assert overridden["ok"] and "You said these 2 long runs are file paths or links" in overridden["html"]
    assert sent_status == 200 and len(server.slack.calls if long else server.sent) >= 1
    assert [entry["long_tokens_overridden"] for entry in read_shares(bridge_env)] == [2]


def test_an_override_names_its_runs_so_another_run_as_many_needs_a_new_one(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path, "<p>Plan</p>")
    digest = server.preview("/p/plan/", CHANNEL_ID, note=PATH_RUNS[0])["long_tokens"]

    other = server.preview("/p/plan/", CHANNEL_ID, note="Ab12Cd34" * 6, long_tokens=digest)
    status, _ = server.share("/p/plan/", CHANNEL_ID, note="Ab12Cd34" * 6, long_tokens=digest)

    assert digest and not other["ok"] and other["long_tokens"] not in ("", digest)
    assert status == 409 and server.sent == []


@pytest.mark.parametrize(
    "secret",
    [
        "password: hunter22-long-enough",
        "Admin password:</p><p>hunter22",
        "ghp_" + "a1B2" * 9,
        "postgres://db.example.com/app",
    ],
    ids=["password after its label", "password on the next line", "named token", "database address"],
)
def test_any_other_secret_beside_a_long_token_is_never_overridden(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path, secret: str
) -> None:
    add_plan_page(bridge_env, tmp_path, f"<p>See {PATH_RUNS[0]}.py</p><p>{secret}</p>")

    page = server.request("GET", "/share?page=/p/plan/")[1]
    preview = server.preview("/p/plan/", CHANNEL_ID)
    status, _ = server.share("/p/plan/", CHANNEL_ID, long_tokens="0" * 64)

    assert 'id="share-form"' not in page and preview["long_tokens"] == "" and not preview["ok"]
    assert status == 409 and server.sent == [] and server.slack.calls == []


def test_an_override_never_clears_a_message_too_long_for_slack() -> None:
    page = SharedPage("word " * 1000 + "\n" + PATH_RUNS[0])

    plan = share.plan_share(page, "")

    assert plan.refusal is not None and "one Slack message holds" in plan.refusal and plan.long_tokens == ()


def test_a_hits_context_shows_its_neighbours_cut_too() -> None:
    runs = ["Ab12Cd34" * 5, "Ef56Gh78" * 5, "Ij90Kl12" * 5]

    plan = share.plan_share(SharedPage(" ".join(runs)), "")

    shown = "".join(hit.before + hit.shortened + hit.after for hit in plan.long_tokens)
    assert len(plan.long_tokens) == 3 and plan.long_tokens_digest
    assert all(run[6:-4] not in shown and run[:10] not in shown for run in runs)


@pytest.mark.parametrize("reverse", [False, True])
def test_runs_that_share_a_start_are_offered_whatever_their_order(reverse: bool) -> None:
    short = PATH_RUNS[0]
    runs = [short, short + "/components/conversations/handlers/validation"]
    text = "\n".join(f"See {run}.py" for run in (runs[::-1] if reverse else runs))

    plan = share.plan_share(SharedPage(text), "")

    assert {hit.run for hit in plan.long_tokens} == set(runs)


def test_the_override_box_is_hidden_with_no_hits_to_override(
    bridge_env: BridgeEnv, server: Server, tmp_path: Path
) -> None:
    add_plan_page(bridge_env, tmp_path)

    page = server.request("GET", "/share?page=/p/plan/")[1]

    assert '<label class="share-override" hidden>' in page and "label.share-override[hidden]{display:none}" in page


@pytest.mark.parametrize(
    "wrapped",
    [
        "ghp_\n" + "a1B2" * 12,
        "Bearer\n" + "Ab12Cd34" * 6,
        "Admin password:\nhunter22",
        "Zx9Qw8" * 4 + "\n" + "Er7Ty6" * 4,
    ],
    ids=["named token", "bearer token", "password", "long token split in two"],
)
def test_a_secret_wrapped_onto_the_next_line_beside_a_long_run_is_never_overridden(wrapped: str) -> None:
    plan = share.plan_share(SharedPage(f"See {PATH_RUNS[0]}.py\n{wrapped}"), "")

    assert plan.refusal is not None and plan.long_tokens == () and plan.long_tokens_digest == ""
