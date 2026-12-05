"""The hosted yes/no and choice classifier both the shadow filter and the review-doc screen call, and the scrubbing
of what is sent to it."""

import http.client
import itertools
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

MODEL = "jev-latest"
_PATH_WORD = r"(?:[A-Za-z]+[0-9]*|[0-9]+|[0-9a-f]{40}|[0-9a-f]{7,12})"
_PATH_SEGMENT = re.compile(rf"[._-]*{_PATH_WORD}(?:[._-]+{_PATH_WORD})*[._-]*")
"""A path's or link's part between slashes: words, numbers and commit hashes, joined by dots, dashes or underscores.
Letters and digits mixed any other way, as in a random token, are not one."""


_URL_SCHEME_BEFORE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*:\Z")
_FILE_NAME = re.compile(r"[^.]\.[A-Za-z]")


def _is_in_path(found: re.Match[str]) -> bool:
    """The long run is part of a file's path, as src/bridge/very_long_name.py, or of a link, not a token."""
    text, start, end = found.string, found.start(), found.end()
    while start and re.match(r"[\w./+=-]", text[start - 1]):
        start -= 1
    while end < len(text) and re.match(r"[\w./+=-]", text[end]):
        end += 1
    segments = [segment for segment in text[start:end].split("/") if segment]
    if len(segments) < 2 or not all(_PATH_SEGMENT.fullmatch(segment) for segment in segments):
        return False
    # Random base64 can split into letter runs at its slashes too; a link's scheme or a file name's
    # dot it never has.
    return bool(_URL_SCHEME_BEFORE.search(text, 0, start) or _FILE_NAME.search(segments[-1]))


_SECRET_RES: tuple[tuple[str | None, re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    (
        "an API token",
        re.compile(
            r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}"
            r"|xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+)"
        ),
        "[secret]",
    ),
    (
        "a password, secret or key after its label",
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*(?:bearer\s+)?\S+"
        ),
        r"\1=[secret]",
    ),
    ("a bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [secret]"),
    (
        "a database or queue address",
        re.compile(r"(?i)\b(mongodb(\+srv)?|postgres(ql)?|mysql|redis|amqp)://\S+"),
        "[connection-string]",
    ),
    ("a login in a link", re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/?#@]+@"), r"\1[login]@"),
    (None, re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[email]"),
    (
        "a long token",
        re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
        lambda m: m.group(0) if re.fullmatch(r"[0-9a-f]{40}", m.group(0)) or _is_in_path(m) else "[long-token]",
    ),
)
"""(kind a refusal names it by, pattern, replacement); an email address is hidden but is no secret."""
_CUSTOMER_TEXT_RE = re.compile(
    r"(?im)((customer|user|client) (said|says|wrote|writes|asked|asks)|conversation text|transcript of|\"role\"\s*:"
    r"|\buser:\s|\bassistant:\s|^\s*(customer|client):|message content:|the (bot|agent) (replied|answered):)"
)


def scrub(text: str) -> str:
    for _, pattern, replacement in _SECRET_RES:
        text = pattern.sub(replacement, text)
    return text


def find_secret_kinds(text: str) -> list[tuple[str, str]]:
    """(where, kind) for each line holding what scrub hides as a secret, never the secret itself; where none does, for
    each two lines with text that hold one read together, as a label above its value or a token wrapped in two, even
    with blank lines between them; and last, for the whole text read as one line."""
    numbered = [(n, line) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
    found = [(f"line {n}", kind) for n, line in numbered if (kind := _find_secret_kind(line))]
    if found:
        return found
    for (n, first), (m, second) in itertools.pairwise(numbered):
        if kind := _find_secret_kind(f"{first} {second}") or _find_secret_kind(first + second):
            found.append((f"lines {n} and {m} read together", kind))
    if not found and (kind := _find_secret_kind(" ".join(text.split()))):
        found.append(("the whole text read as one line", kind))
    return found


def _find_secret_kind(text: str) -> str | None:
    return next((kind for kind, pattern, hide in _SECRET_RES if kind and pattern.sub(hide, text) != text), None)


def quotes_customer(text: str) -> bool:
    return bool(_CUSTOMER_TEXT_RE.search(text))


@dataclass(frozen=True)
class ModelAnswer:
    answers: dict[str, object] | None
    error: str | None
    latency_ms: int


def call_model(url: str, key_file: str, state: object, questions: dict[str, object], timeout_s: float) -> ModelAnswer:
    """One call to the classifier. The key is read for each call and kept nowhere; an error text never carries it."""
    started = time.monotonic()

    key = ""

    def failed(error: str) -> ModelAnswer:
        for part in key.split():
            error = error.replace(part, "[key]")
        return ModelAnswer(answers=None, error=error[:200], latency_ms=round((time.monotonic() - started) * 1000))

    try:
        key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        return failed(f"key file unreadable: {type(exc).__name__}")
    if not key:
        return failed("key file empty")
    body = json.dumps({"state": state, "model": MODEL, "questions": questions}).encode()
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            answer = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode(errors="replace")[:300]
        except (OSError, http.client.HTTPException):
            detail = ""
        return failed(f"http {exc.code}: {scrub(detail)}")
    except TimeoutError:
        return failed("timeout")
    except urllib.error.URLError as exc:
        reason = "timeout" if isinstance(exc.reason, TimeoutError) else str(exc.reason)
        return failed(reason)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # The name only: a malformed key shows up in the text of some of these.
        return failed(type(exc).__name__)
    answers = cast(dict[str, object], answer).get("answers") if isinstance(answer, dict) else None
    if not isinstance(answers, dict):
        return failed("no answers in the reply")
    return ModelAnswer(
        answers=cast(dict[str, object], answers), error=None, latency_ms=round((time.monotonic() - started) * 1000)
    )
