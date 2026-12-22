import http.client
import json
import re
import sqlite3
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from itertools import groupby
from typing import Any
from urllib.parse import urlsplit

from bridge.config import Config
from bridge.db import now_ms, transaction
from bridge.errlog import log_error
from bridge.pages import DEFAULT_PORT
from bridge.review_doc_check import find_sandbox_urls
from bridge.review_github import GitHubError, run_gh

GH_TIMEOUT_S = 15.0
DETAILS_MARK = "**Namespace:**"
_HOW_TO_TEST_RE = re.compile(r"how to test\b", re.IGNORECASE)
NO_HOW_TO_TEST = "no How to test section in the doc yet"
_LOGIN_RE = re.compile(r"^- ([^:\n]+): `([^`\n]*)` / `([^`\n]*)`\s*$", re.MULTILINE)
_URL_RE = re.compile(r"https?://[^\s<>`]+")
_VALUE_RE = r"\*\*{label}:\*\*[ \t]*`?([^`\n]*)`?"

CARD_STYLE = """
:root { color-scheme: light dark; --muted: #59636e; --tint: rgba(110,118,129,.12); --link: #0b5ad8; }
@media (prefers-color-scheme: dark) { :root { --muted: #9198a1; --link: #6ea8fe; } }
body { font: 17px/1.5 system-ui, sans-serif; max-width: 52rem; margin: 1.5rem auto; padding: 0 1rem; }
a { color: var(--link); }
header { padding: .6rem 1rem; border-radius: 14px; background: var(--tint); }
header .share { float: right; font-size: .85rem; }
.kicker { font-size: .75rem; letter-spacing: .06em; text-transform: uppercase; color: var(--muted); }
h1 { font-size: 1.5rem; margin: .2rem 0; }
.warn { margin: 1rem 0; padding: .5rem 1rem; border-radius: 10px; background: rgba(154,103,0,.14); font-size: .9rem; }
table { width: 100%; border-spacing: 0; margin: 1rem 0; }
td { padding: .35rem .6rem; vertical-align: baseline; } tr:nth-child(odd) td { background: var(--tint); }
td:first-child { white-space: nowrap; color: var(--muted); width: 1%; }
code { font: .88em ui-monospace, monospace; background: var(--tint); padding: .08em .4em; border-radius: 6px; }
button { margin-left: .4rem; font: inherit; font-size: .8rem; cursor: pointer; }
h2 { font-size: 1.25rem; margin-top: 1.8rem; } li { margin: .35em 0; }
.exp, .note { color: var(--muted); }
li, p { white-space: pre-line; }
"""

CARD_SCRIPT = """
document.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-copy]");
  if (!button) return;
  const was = button.textContent;
  const say = (word) => { button.textContent = word; setTimeout(() => { button.textContent = was; }, 1200); };
  navigator.clipboard.writeText(button.dataset.copy).then(() => say("copied"), () => say("copy failed"));
});
"""


@dataclass(frozen=True)
class Login:
    role: str
    user: str
    password: str


@dataclass(frozen=True)
class SandboxDetails:
    app: str
    chat: str
    namespace: str
    image: str
    logins: tuple[Login, ...]


def parse_sandbox_comment(body: str) -> SandboxDetails:
    def value(label: str) -> str:
        found = re.search(_VALUE_RE.format(label=label), body)
        return found.group(1).strip() if found else ""

    logins = tuple(Login(role.strip(), user, password) for role, user, password in _LOGIN_RE.findall(body))
    return SandboxDetails(value("App"), value("Chat"), value("Namespace"), value("Image"), logins)


def fetch_sandbox_comment(repo: str, number: int) -> str | None:
    """The newest github-actions comment holding the sandbox details, in one gh call; None when the PR has none."""
    select = f'select(.user.login == "github-actions[bot]" and (.body | contains("{DETAILS_MARK}")))'
    out = run_gh(
        ["api", f"repos/{repo}/issues/{number}/comments", "--paginate", "--jq", f".[] | {select} | .body | @json"],
        GH_TIMEOUT_S,
    )
    lines = [line for line in out.splitlines() if line.strip()]
    return str(json.loads(lines[-1])) if lines else None


# Private-use characters mark a link inside a line's plain text: start, address, middle, shown text, end.
_LINK_START, _LINK_MIDDLE, _LINK_END = "\ue000", "\ue001", "\ue002"
_MARKED_LINK_RE = re.compile(
    f"{_LINK_START}([^{_LINK_MIDDLE}]*){_LINK_MIDDLE}([^{_LINK_START}{_LINK_END}]*){_LINK_END}"
)
# A web address or a dashboard path: browsers read "/\\" and a "/" with a tab after it as the start of another host.
_CARD_HREF_RE = re.compile(r"(?:https?://|/(?!/))[^\s\\\x00-\x1f\ue000-\ue002]*")
_MARKS_RE = re.compile(f"{_LINK_START}[^{_LINK_MIDDLE}]*{_LINK_MIDDLE}|{_LINK_END}")
# Text shown as it is up to a bare address; the punctuation that ends a sentence is not part of the address.
_BARE_URL_RE = re.compile(r"https?://[^\s<>`\"'\ue000-\ue002]*[^\s<>`\"'\ue000-\ue002.,;:!?)\]]")


class _SectionReader(HTMLParser):
    """The 'How to test' section, an h2/h3 heading's or a <details> whose <summary> says so: its paragraphs and list
    items, each with whether it is an ol step. A link to a web address or a dashboard page is marked in the text."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[tuple[str, bool]] = []
        self.found = False
        self._level = 0
        self._heading: str | None = None
        self._text: list[str] = []
        self._numbers: list[int] = []
        self._skip = 0
        self._pre = 0
        self._in_link = False
        self._done = False
        self._details = 0
        self._fold: int | None = None
        self._summary: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("h2", "h3"):
            self.flush()
            if self.found and int(tag[1]) <= self._level:
                self._done = True
            self._heading = ""
        elif tag == "details":
            self._details += 1
        elif tag == "summary":
            self.flush()
            self._summary = ""
        elif tag in ("script", "style"):
            self._skip += 1
        elif tag == "pre":
            self._pre += 1
        elif tag == "br":
            self._text.append("\n")
        elif tag == "a" and self.found and not self._done:
            href = (dict(attrs).get("href") or "").strip()
            self._in_link = bool(_CARD_HREF_RE.fullmatch(href))
            if self._in_link:
                self._text.append(f"{_LINK_START}{href}{_LINK_MIDDLE}")
        elif tag == "ol":
            self._numbers.append(0)
        elif tag in ("p", "li", "ul"):
            self.flush()
            if tag == "li" and self._numbers:
                self._numbers[-1] += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h2", "h3") and self._heading is not None:
            if _HOW_TO_TEST_RE.match(self._heading.strip()) and not self.found:
                self.found, self._level = True, int(tag[1])
            self._heading = None
        elif tag == "summary" and self._summary is not None:
            if self._details and not self.found and _HOW_TO_TEST_RE.match(self._summary.strip()):
                self.found, self._fold = True, self._details
            self._summary = None
            self.flush()
        elif tag == "details":
            if self._fold == self._details:
                self.flush()
                self._done = True
            self._details = max(0, self._details - 1)
        elif tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
        elif tag == "a" and self._in_link:
            self._text.append(_LINK_END)
            self._in_link = False
        elif tag == "ol" and self._numbers:
            self.flush()
            self._numbers.pop()
        elif tag in ("p", "li", "ul"):
            self.flush()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        data = re.sub("[\ue000-\ue002]", "", data)
        if self._summary is not None:
            self._summary += data
        if self._heading is not None:
            self._heading += data
        elif self.found and not self._done:
            self._text.append(data if self._pre else re.sub(r"\s+", " ", data))

    def flush(self) -> None:
        text = "\n".join(line.strip() for line in "".join(self._text).split("\n")).strip()
        self._text = []
        if text:
            self.lines.append((text, bool(self._numbers)))


def read_how_to_test(doc_html: str) -> tuple[tuple[str, bool], ...]:
    reader = _SectionReader()
    reader.feed(doc_html)
    reader.close()
    reader.flush()
    return tuple(reader.lines)


def _link(url: str) -> str:
    if not url:
        return "none"
    return _render_link(url, url) if _URL_RE.fullmatch(url) else escape(url)


def _copy_button(text: str) -> str:
    return f'<button type="button" data-copy="{escape(text, quote=True)}">copy</button>'


def _render_step(text: str) -> str:
    do, arrow, expected = text.partition("→")
    return _render_text(do.strip()) + (f' <span class="exp">→ {_render_text(expected.strip())}</span>' if arrow else "")


def _render_text(text: str) -> str:
    """The line as HTML, its marked links and bare addresses clickable."""
    out: list[str] = []
    end = 0
    for link in _MARKED_LINK_RE.finditer(text):
        out += [_render_bare_urls(text[end : link.start()]), _render_link(link.group(1), link.group(2))]
        end = link.end()
    return "".join(out) + _render_bare_urls(text[end:])


def _render_bare_urls(text: str) -> str:
    out: list[str] = []
    end = 0
    text = _MARKS_RE.sub("", text)
    for url in _BARE_URL_RE.finditer(text):
        out += [escape(text[end : url.start()]), _render_link(url.group(), url.group())]
        end = url.end()
    return "".join(out) + escape(text[end:])


def _render_link(href: str, shown: str) -> str:
    return f'<a href="{escape(href)}" target="_blank" rel="noopener">{escape(shown)}</a>'


def _render_how_to_test(lines: Sequence[tuple[str, bool]] | None) -> str:
    if not lines:
        return f'<p class="note">{NO_HOW_TO_TEST}</p>'
    out: list[str] = []
    for is_step, group in groupby(lines, key=lambda line: line[1]):
        texts = [text for text, _ in group]
        if is_step:
            out.append("<ol>" + "".join(f"<li>{_render_step(t)}</li>" for t in texts) + "</ol>")
        else:
            out.extend(f"<p>{_render_text(t)}</p>" for t in texts)
    return "".join(out)


@dataclass(frozen=True)
class SandboxCard:
    repo: str
    number: int
    title: str
    details: SandboxDetails | None
    problem: str | None
    how_to_test: tuple[tuple[str, bool], ...] | None


def render_card(card: SandboxCard, doc_url: str | None) -> str:
    repo, number, title, details, problem = card.repo, card.number, card.title, card.details, card.problem
    share_url = escape(f"/share?page=/reviews/{repo}/{number}/sandbox", quote=True)
    rows: list[tuple[str, str]] = []
    login_rows: list[tuple[str, str]] = []
    after: list[tuple[str, str]] = []
    if details is None:
        rows.append(("Sandbox", escape(problem or "no sandbox details")))
    else:
        rows += [("Sandbox", _link(details.app)), ("Chat", _link(details.chat))]
        for login in details.logins:
            login_rows.append(
                (
                    escape(login.role),
                    f"<code>{escape(login.user)}</code>{_copy_button(login.user)} / "
                    f"<code>{escape(login.password)}</code>{_copy_button(login.password)}",
                )
            )
        after += [
            ("Namespace", f"<code>{escape(details.namespace)}</code>"),
            ("Image", f"<code>{escape(details.image)}</code>"),
        ]
    github = (
        f'<a href="https://github.com/{escape(repo)}/pull/{number}" target="_blank" rel="noopener">GitHub #{number}</a>'
    )
    doc = (
        f'<a href="{escape(doc_url, quote=True)}" target="_blank" rel="noopener">review doc</a>'
        if doc_url
        else '<span class="note">no review doc yet</span>'
    )
    after.append(("PR · review doc", f"{github} · {doc}"))

    def render_rows(part: list[tuple[str, str]]) -> str:
        return "".join(f"<tr><td>{label}</td><td>{value}</td></tr>" for label, value in part)

    # The same markers as the PR comment's, so an agent that reads the card with curl gets the logins hidden by the
    # shell hook, as it does for the comment.
    logins = f"<!-- sandbox-logins -->{render_rows(login_rows)}<!-- /sandbox-logins -->" if login_rows else ""
    table = render_rows(rows) + logins + render_rows(after)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>sandbox</title>'
        f"<style>{CARD_STYLE}</style></head><body>"
        f'<header><a class="share" href="{share_url}">Share to Slack</a>'
        f'<span class="kicker">{escape(repo)} · PR #{number}</span><h1>{escape(title)}</h1></header>'
        '<div class="warn">This card holds sandbox test passwords. Only this Mac serves it; nothing is stored.</div>'
        f"<table>{table}</table><h2>How to test</h2>{_render_how_to_test(card.how_to_test)}"
        f"<script>{CARD_SCRIPT}</script></body></html>"
    )


def read_card(repo: str, number: int, title: str, doc_html: str | None) -> SandboxCard:
    details: SandboxDetails | None = None
    problem: str | None = None
    try:
        comment = fetch_sandbox_comment(repo, number)
    except (GitHubError, ValueError) as error:
        problem = f"could not read the sandbox comment: {error}"
    else:
        if comment is None:
            problem = "this PR has no sandbox details comment yet"
        else:
            details = parse_sandbox_comment(comment)
    how = read_how_to_test(doc_html) if doc_html is not None else None
    return SandboxCard(repo, number, title, details, problem, how)


def build_card(repo: str, number: int, title: str, doc_html: str | None, doc_url: str | None) -> str:
    return render_card(read_card(repo, number, title, doc_html), doc_url)


def map_card_to_slack_text(card: SandboxCard) -> str:
    """The card as a colleague reads it in Slack: what it links to and its test logins; the review doc's address is
    this machine's, so it is left out."""
    lines = [f"**{card.title}**", f"{card.repo} PR #{card.number}: https://github.com/{card.repo}/pull/{card.number}"]
    if card.details is None:
        lines.append(f"Sandbox: {card.problem or 'no sandbox details'}")
    else:
        details = card.details
        lines += [f"Sandbox: {details.app or 'none'}", f"Chat: {details.chat or 'none'}"]
        lines += [f"{login.role}: `{login.user}` / `{login.password}`" for login in details.logins]
        lines += [f"Namespace: `{details.namespace}`", f"Image: `{details.image}`"]
    lines += ["", "**How to test**"]
    if not card.how_to_test:
        lines.append(NO_HOW_TO_TEST)
    step = 0
    for text, is_step in card.how_to_test or ():
        step = step + 1 if is_step else 0
        lines.append(f"{step}. {text}" if is_step else text)
    return "\n".join(lines)


SANDBOX_ALIVE_TTL_MS = 5 * 60_000
SANDBOX_PROBE_TIMEOUT_S = 4.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def is_sandbox_alive(url: str) -> bool:
    """Any answer below 500 from the app address. A dead namespace answers 404 from the ingress default, 502/503, or
    does not answer at all, so a refused, timed-out, unresolvable or malformed answer counts as dead. A redirect is
    the sandbox's own answer and is not followed: another endpoint's state is not the sandbox's."""
    try:
        with _OPENER.open(url, timeout=SANDBOX_PROBE_TIMEOUT_S) as response:
            return int(response.status) < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500 and exc.code != 404
    except (OSError, ValueError, http.client.HTTPException):
        return False


DOC_PROBE_MAX_DEAD = 3
DOC_PROBE_BUDGET_S = 15.0


def convert_app_link_to_card_link(url: str, config: Config) -> str | None:
    """The sandbox card's address (logins and test steps) for a link to a sandbox's bare front page; None for a link
    to a page inside it, or to anything else."""
    parts = urlsplit(url)
    host_form = _build_sandbox_host_form(config)
    match = re.fullmatch(host_form, (parts.hostname or "").lower()) if host_form else None
    if not match or not config.sandbox_repos or parts.path.strip("/") or parts.query or parts.fragment:
        return None
    return f"http://127.0.0.1:{DEFAULT_PORT}/reviews/{config.sandbox_repos[0]}/{match.group(1)}/sandbox"


def _build_sandbox_host_form(config: Config) -> str | None:
    host = urlsplit(config.sandbox_app_url).hostname or ""
    return re.escape(host).replace(r"\{number\}", r"(\d+)") if "{number}" in host else None


def find_dead_sandbox_claims(page: str, config: Config) -> tuple[list[str], int, int]:
    """(dead app addresses, probed, cited) for the sandboxes the doc cites (host in the sandbox_app_url form), one
    probe per PR number at its app address, as the PRs table does. Probing stops at DOC_PROBE_MAX_DEAD dead or
    DOC_PROBE_BUDGET_S spent. Nothing is checked when the pattern is unset or its host has no {number}."""
    host_form = _build_sandbox_host_form(config)
    if host_form is None:
        return [], 0, 0
    numbers: dict[str, None] = {}
    for url in find_sandbox_urls(page):
        match = re.fullmatch(host_form, (urlsplit(url.strip()).hostname or "").lower())
        if match:
            numbers[match.group(1)] = None
    started = time.monotonic()
    dead: list[str] = []
    probed = 0
    for number in numbers:
        if len(dead) >= DOC_PROBE_MAX_DEAD or time.monotonic() - started >= DOC_PROBE_BUDGET_S:
            break
        address = config.sandbox_app_url.format(number=number)
        probed += 1
        if not is_sandbox_alive(address):
            dead.append(address)
    return dead, probed, len(numbers)


_PROBE_ROUND = threading.Lock()


OpenConnection = Callable[[], AbstractContextManager[sqlite3.Connection]]


def probe_sandboxes(
    conn: sqlite3.Connection, config: Config, now: int, open_connection: OpenConnection
) -> threading.Thread | None:
    """Starts a round that stores whether each open PR's sandbox answers, for those not looked at within the TTL: the
    PRs table links the card only for a live one. One daemon thread asks them one at a time and stores each answer as
    it comes, so the poll never waits and at most one request is in flight; a round that finds the previous one still
    running is skipped. Returns the thread, or None when nothing was started."""
    if not config.sandbox_app_url:
        return None
    due = [
        (str(r["ref"]), config.sandbox_app_url.format(number=r["number"]))
        for r in conn.execute(
            "SELECT ref, repo, number FROM review_prs WHERE closed_at IS NULL "
            "AND (sandbox_checked_at IS NULL OR sandbox_checked_at < ?)",
            (now - SANDBOX_ALIVE_TTL_MS,),
        )
        if config.has_sandbox(str(r["repo"]))
    ]
    if not due or not _PROBE_ROUND.acquire(blocking=False):
        return None
    thread = threading.Thread(target=_probe_round, args=(due, open_connection), daemon=True)
    thread.start()
    return thread


def _probe_round(due: list[tuple[str, str]], open_connection: OpenConnection) -> None:
    try:
        for ref, url in due:
            alive = is_sandbox_alive(url)
            with open_connection() as conn, transaction(conn):
                conn.execute(
                    "UPDATE review_prs SET sandbox_alive = ?, sandbox_checked_at = ? WHERE ref = ?",
                    (int(alive), now_ms(), ref),
                )
    except Exception:
        log_error("sandbox_probe", traceback.format_exc())
    finally:
        _PROBE_ROUND.release()
