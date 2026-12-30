import json
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from bridge.classifier import ModelAnswer, call_model, quotes_customer, scrub
from bridge.config import Config, map_toml_to_config

FAKE_KEY = "fake-key-0123456789"
QUESTIONS: dict[str, object] = {"tone": {"type": "choice", "instructions": "Is it plain?"}}


def _ask(url: str, key_file: str, timeout_s: float = 3.0) -> ModelAnswer:
    return call_model(url, key_file, "The button is blue.", QUESTIONS, timeout_s)


def test_secrets_are_scrubbed() -> None:
    token = "ghp_" + "A" * 30

    text = scrub(f"deployed, token={token} and {'sk-' + 'b' * 20}, mail dev@example.com, db postgres://u:p@h/x")

    assert token not in text and "sk-bbbb" not in text and "dev@example.com" not in text and "u:p@h" not in text
    assert "[secret]" in text and "[email]" in text and "[connection-string]" in text


@pytest.mark.parametrize(
    "body",
    [
        'config {"password": "hunter2-invented"}',
        "Authorization: Bearer hunter2-invented",
        "curl -H bearer hunter2-invented",
    ],
)
def test_quoted_and_bearer_credentials_are_scrubbed(body: str) -> None:
    assert "hunter2" not in scrub(body)


@pytest.mark.parametrize(
    "body",
    [
        'the customer said "my card was charged twice"',
        'The customer says "where is my order"',
        "Ticket:\nCustomer: my card was charged twice",
    ],
)
def test_a_customers_words_are_told_apart(body: str) -> None:
    assert quotes_customer(body) and not quotes_customer("the customer page is deployed")


class _Api(BaseHTTPRequestHandler):
    reply: ClassVar[tuple[int, object]] = (200, {})
    delay_s: ClassVar[float] = 0.0
    seen: ClassVar[list[tuple[str, dict[str, object]]]] = []

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.headers["Authorization"], body))
        time.sleep(self.delay_s)
        status, payload = self.reply
        data = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def api(tmp_path: Path) -> Generator[tuple[str, str]]:
    _Api.reply, _Api.delay_s, _Api.seen = (200, {}), 0.0, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    key_file = tmp_path / "key"
    key_file.write_text(FAKE_KEY + "\n")
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/systemone", str(key_file)
    server.shutdown()


def test_a_call_returns_the_answers_and_sends_the_key_only_in_its_header(api: tuple[str, str]) -> None:
    url, key_file = api
    _Api.reply = (200, {"answers": {"tone": {"choice": "yes"}}})

    answer = _ask(url, key_file)

    assert (answer.answers, answer.error) == ({"tone": {"choice": "yes"}}, None)
    [(auth, body)] = _Api.seen
    assert auth == f"Bearer {FAKE_KEY}" and FAKE_KEY not in json.dumps(body)
    assert (body["state"], body["questions"]) == ("The button is blue.", QUESTIONS)


def test_a_slow_model_times_out(api: tuple[str, str]) -> None:
    url, key_file = api
    _Api.delay_s = 1.0

    answer = _ask(url, key_file, timeout_s=0.2)

    assert (answer.answers, answer.error) == (None, "timeout")
    assert answer.latency_ms < 900


def test_an_http_error_never_carries_the_key(api: tuple[str, str]) -> None:
    url, key_file = api
    _Api.reply = (401, {"error": f"bad key {FAKE_KEY}"})

    answer = _ask(url, key_file)

    assert answer.answers is None and answer.error is not None
    assert answer.error.startswith("http 401") and FAKE_KEY not in answer.error


def test_a_missing_key_file_or_bad_answer_is_an_error(api: tuple[str, str], tmp_path: Path) -> None:
    url, key_file = api
    assert _ask(url, str(tmp_path / "none")).error == "key file unreadable: FileNotFoundError"
    _Api.reply = (200, {})
    assert _ask(url, key_file).error == "no answers in the reply"


def test_a_malformed_key_never_shows_in_the_error(api: tuple[str, str], tmp_path: Path) -> None:
    url, _ = api
    key_file = tmp_path / "two-line-key"
    key_file.write_text("fake-part-one\nfake-part-two\n")

    answer = _ask(url, str(key_file))

    assert answer.answers is None and answer.error is not None
    assert "fake-part" not in answer.error


def test_a_config_with_the_removed_wake_up_filters_keys_still_loads() -> None:
    config = map_toml_to_config(
        {
            "shadow_filter": True,
            "shadow_filter_threshold": 0.2,
            "shadow_filter_live": True,
            "shadow_filter_refusal_phrases": ["Live now:"],
            "shadow_filter_key_file": "~/k",
            "shadow_filter_url": "u",
        }
    )

    assert config == Config(shadow_filter_key_file="~/k", shadow_filter_url="u")
