"""Sharing a served page with a colleague or a channel in Slack, from the owner's account by the same sender as review
posts: the page's text as one message, or a page too long for one as its one-file HTML with a short message. The
owner's click on Send is the OK."""

import base64
import hashlib
import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from html import escape, unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from bridge.classifier import LONG_TOKEN, find_long_tokens, find_secret_kinds
from bridge.config import Config, state_dir
from bridge.doc_nav import ADDED
from bridge.page_check import BLOCK_TAGS
from bridge.page_download import LOCAL_HOSTS
from bridge.review_post import (
    ANSWER_LOST,
    DRY_RUN,
    FAILED,
    NO_ANSWER,
    POSTED,
    POSTED_NO_LINK,
    SEND_TOOL,
    SLACK_MESSAGE_LINK,
    SendOutcome,
    read_tool_answer,
    run_approved_call,
    send_to_slack,
)
from bridge.sandbox_card import SandboxCard, map_card_to_slack_text

SHARE_MAX_CHARS = 4000
"""Page text one message carries; with a note it stays under the 5000 characters Slack takes in one message."""
SHARES_LOG = "slack-shares.log"
UPLOAD_URL_TOOL = "mcp__claude_ai_Slack__slack_get_file_upload_url"
COMPLETE_UPLOAD_TOOL = "mcp__claude_ai_Slack__slack_complete_file_upload"
UPLOAD_TIMEOUT_S = 120
_UPLOAD_URL = re.compile(r"https://files\.slack\.com/[^\s\"'<>\\]+")
_FILE_ID = re.compile(r"\bF[A-Z0-9]{8,}\b")
_DIRECT_MESSAGE = re.compile(r"/archives/(D[A-Z0-9]{6,20})/")
_PERSON_ID = re.compile(r"[UW][A-Z0-9]{6,20}")
SHARED_PATH = re.compile(r"/p/([a-z0-9-]{1,80})/?|/reviews/([\w.-]+/[\w.-]+)/(\d{1,9})/(doc|sandbox)")
_TYPED_CHANNEL = re.compile(r"#[a-z0-9][a-z0-9._-]{0,79}|[CG][A-Z0-9]{6,20}")
_TEST_NAMESPACE = re.compile(r"pr-\d{1,9}")
# A content digest, as an image reference carries, is a hash anyone may read; as a long token it would be refused.
_CONTENT_DIGEST = re.compile(r"\bsha256:[0-9a-f]{64}\b")
_SLACK_CODE = re.compile(r"((?s:```.*?```)|`[^`\n]*`)")
_HIDDEN_TAGS = ("script", "style", "template", "title", "noscript")
# Control characters no page text holds: they carry a <pre> block's lines through the per-line whitespace clean-up.
_CODE_MARK = "\x1e"
_CODE_LINE = "\x1f"


class ShareError(Exception):
    pass


@dataclass(frozen=True)
class SharedFile:
    name: str
    data: bytes
    checked_text: str
    """What the secret check reads for the file, beside the page's text: see map_download_to_checked_text."""


@dataclass(frozen=True)
class SharedPage:
    text: str
    test_logins: tuple[str, ...] = ()
    """Sandbox test users and passwords the secret check lets through: only a pr-<number> sandbox card has them."""
    refusal: str | None = None
    file: SharedFile | None = None
    """The page as one HTML file, as ⤓ HTML downloads it: what goes out when the text is too long for one message."""


@dataclass(frozen=True)
class LongTokenHit:
    """A long-token hit as the owner sees it before overriding: 20 characters each side, the run cut to its ends."""

    before: str
    shortened: str
    after: str
    run: str
    """The whole run: kept to bind the owner's override to it, never shown."""


@dataclass(frozen=True)
class SharePlan:
    """What Send sends: the message, or the file with the message that goes with it."""

    message: str
    file: SharedFile | None
    refusal: str | None
    long_tokens: tuple[LongTokenHit, ...] = ()
    """When long tokens are the only reason for the refusal: each hit, for the owner to override."""
    long_tokens_digest: str = ""
    """What the owner's override names: these exact runs, so another run, even as many, needs a new one."""
    overridden: int = 0
    """How many long-token hits the owner said are paths or links, not secrets; the refusal is then cleared."""


class _SlackText(HTMLParser):
    """The text a reader sees, one block per line, list items as "- ", headings bold and links that lead off this
    machine as [text](url). A <pre> block stays as written, in a code fence. A Mermaid diagram's source is left out: as
    text it reads as code."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden: list[str] = []
        self._links: list[tuple[str | None, int]] = []
        self._pre_at: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden:
            self._hidden += [tag] if tag == self._hidden[0] else []
            return
        values = dict(attrs)
        if tag in _HIDDEN_TAGS or "mermaid" in (values.get("class") or "").split():
            self._hidden = [tag]
        elif tag == "pre" and self._pre_at is None:
            self._pre_at = len(self.parts)
        elif tag == "a":
            self._links.append((values.get("href"), len(self.parts)))
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in ("h1", "h2", "h3", "h4"):
            self.parts.append("\n**")
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag == self._hidden[0]:
                self._hidden.pop()
            return
        if tag == "a" and self._links:
            href, at = self._links.pop()
            if href is not None and _is_shareable_link(href):
                text = " ".join("".join(self.parts[at:]).split())
                self.parts[at:] = [href if not text or text == href else f"[{text}]({href})"]
        elif tag == "pre" and self._pre_at is not None:
            code = "".join(self.parts[self._pre_at :]).strip("\n")
            self.parts[self._pre_at :] = ["\n" + _CODE_MARK + code.replace("\n", _CODE_LINE) + "\n"]
            self._pre_at = None
        elif tag in ("h1", "h2", "h3", "h4"):
            self.parts.append("**\n")
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def _is_shareable_link(href: str) -> bool:
    try:
        parts = urlsplit(href.strip())
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(host) and host not in LOCAL_HOSTS and host != "0.0.0.0"


def map_html_to_slack_text(page: str) -> str:
    reader = _SlackText()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    lines = (_map_line_to_slack(line) for line in "".join(reader.parts).split("\n"))
    return "\n".join(line for line in lines if line and line != "-" and line != "****")


def _map_line_to_slack(line: str) -> str:
    if line.startswith(_CODE_MARK):
        return "```\n" + line.removeprefix(_CODE_MARK).replace(_CODE_LINE, "\n") + "\n```"
    return " ".join(line.split())


def map_card_to_shared_page(card: SandboxCard) -> SharedPage:
    """Test logins go out only from a pr-<number> sandbox: any other namespace may be a shared or real one."""
    text = map_card_to_slack_text(card)
    logins = card.details.logins if card.details is not None else ()
    if not logins:
        return SharedPage(text)
    namespace = card.details.namespace if card.details is not None else ""
    if not _TEST_NAMESPACE.fullmatch(namespace):
        refusal = (
            f"its logins are shared only from a pr-<number> sandbox, and this one's namespace is "
            f"{namespace or 'not given'}"
        )
        return SharedPage(text, refusal=refusal)
    return SharedPage(text, tuple(value for login in logins for value in (login.user, login.password) if value))


def plan_share(page: SharedPage, note: str, channel_id: str = "", overridden: str = "") -> SharePlan:
    """The page's text as one message with the note on top, or, too long for one, its file with the note (or the
    file's name) as the message. note is the owner's, its @names already made mentions. overridden is the digest of
    the long-token runs the owner said are not secrets: it clears a refusal that has exactly those runs as its only
    reason."""
    message = build_share_message(note, page.text)
    if len(message) <= SHARE_MAX_CHARS or page.file is None:
        checked, as_file, plan = message, False, SharePlan(message, None, None)
    else:
        checked = f"{note}\n\n{page.text}\n\n{page.file.checked_text}"
        as_file, plan = True, SharePlan(note or page.file.name, page.file, None)
    refusal = find_share_refusal(page, checked, as_file)
    too_long = not as_file and len(checked) > SHARE_MAX_CHARS
    hits = find_long_token_hits(page, checked) if refusal and not too_long else ()
    digest = map_long_tokens_to_digest(hits) if hits else ""
    if digest and overridden == digest:
        refusal, plan = None, replace(plan, overridden=len(hits))
    if refusal is None and as_file and channel_id.startswith("#"):
        refusal = "a file goes to a channel by its id, like C0123456789, not by its #name"
    return replace(plan, refusal=refusal, long_tokens=hits, long_tokens_digest=digest)


def map_long_tokens_to_digest(hits: tuple[LongTokenHit, ...]) -> str:
    return hashlib.sha256("\0".join(sorted(hit.run for hit in hits)).encode()).hexdigest()


def find_long_token_hits(page: SharedPage, checked: str) -> tuple[LongTokenHit, ...]:
    """Each long-token hit in what is checked when those are the only secrets there, else none: a password, a named
    token or an address is never overridden, nor a token seen only across two lines, which shows no hit."""
    scanned = _map_checked_to_scanned(page, checked)
    if page.refusal is not None or find_secret_kinds(scanned, skipped_kind=LONG_TOKEN):
        return ()
    # Each run is cut where it was found, so a hit's context never shows a neighbour whole and no run reshapes another.
    hits: dict[str, LongTokenHit] = {}
    cut_lines: list[str] = []
    for line in scanned.splitlines():
        cut, last = "", 0
        cuts: list[tuple[int, str, str]] = []
        for hit in find_long_tokens(line):
            run = hit.group(0)
            cut += line[last : hit.start()]
            cuts.append((len(cut), f"{run[:6]}…{run[-4:]}", run))
            cut += cuts[-1][1]
            last = hit.end()
        cut += line[last:]
        for at, shortened, run in cuts:
            after = at + len(shortened)
            hits.setdefault(run, LongTokenHit(cut[max(0, at - 20) : at], shortened, cut[after : after + 20], run))
        cut_lines.append(cut)
    # find_secret_kinds stops at the lines that hold a secret: with the runs cut, a token split over two lines shows.
    return tuple(hits.values()) if hits and not find_secret_kinds("\n".join(cut_lines)) else ()


def find_share_refusal(page: SharedPage, message: str, as_file: bool = False) -> str | None:
    """Why the message, or the file whose text and note it holds, may not go out, or None."""
    if page.refusal is not None:
        return page.refusal
    if len(message) > SHARE_MAX_CHARS and not as_file:
        return (
            f"the message is {len(message):,} characters as sent, with Slack's escaping and the note, and one Slack "
            f"message holds {SHARE_MAX_CHARS:,}"
        )
    found = find_secret_kinds(_map_checked_to_scanned(page, message))
    if not found:
        return None
    where = "; ".join(f"{place}: what looks like {kind}" for place, kind in found[:3])
    more = f" and {len(found) - 3} more lines" if len(found) > 3 else ""
    return f"a page with a secret is never shared: {where}{more}"


def _map_checked_to_scanned(page: SharedPage, checked: str) -> str:
    scanned = _CONTENT_DIGEST.sub("sha256:", checked)
    for value in page.test_logins:
        scanned = scanned.replace(f"`{value}`", "``")
    return scanned


_DATA_URL = re.compile(r"data:([\w/+.-]*)((?:;[\w=-]+)*),([^\"'()<>\s]*)")
_ATTRIBUTE = r"""\s+([^\s"'<>/=]+)(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?"""
_SCRIPT_OR_STYLE = re.compile(rf"<(script|style)((?:{_ATTRIBUTE})*)\s*>(.*?)</\1\s*>", re.S | re.I)


def _drop_bridge_added_block(found: re.Match[str]) -> str:
    names = {name.lower() for name in re.findall(_ATTRIBUTE, found.group(2))}
    return "" if ADDED in names else found.group(0)


def map_download_to_checked_text(source: str, embedded: list[tuple[str, bytes]]) -> str:
    """The page's own HTML and every file its download writes into it, with each data: URL decoded: all the text the
    file carries. Without bridge's own style blocks, whose hashes read as long tokens, and without images, audio,
    video and fonts, which a text check cannot read."""
    own = _SCRIPT_OR_STYLE.sub(_drop_bridge_added_block, source)
    # Attributes reach the reader decoded, and the page's text, read apart, leaves them out.
    texts = [own, unescape(own)]
    texts += [data.decode("utf-8", "replace") for kind, data in embedded if not _is_media(kind)]
    return "\n".join(_DATA_URL.sub(_decode_data_url, text) for text in texts)


def _is_media(kind: str) -> bool:
    kind = kind.lower()
    return kind.startswith(("image/", "audio/", "video/", "font/")) and not kind.startswith("image/svg")


def _decode_data_url(found: re.Match[str]) -> str:
    kind, parameters, payload = found.groups()
    if _is_media(kind):
        return "data:"
    try:
        data = base64.b64decode(payload) if ";base64" in parameters.lower() else urllib.parse.unquote_to_bytes(payload)
    except ValueError:
        return found.group(0)
    return f"data: {data.decode('utf-8', 'replace')} "


def map_page_to_digest(page: SharedPage) -> str:
    """What the share page showed: its text and, for a long page, its file's bytes."""
    return hashlib.sha256(page.text.encode() + b"\0" + (page.file.data if page.file else b"")).hexdigest()


def map_shared_path_to_key(path: str) -> tuple[str | None, ...]:
    """One key for every spelling of a page's address, as /p/x and /p/x/."""
    match = SHARED_PATH.fullmatch(path)
    return match.groups() if match is not None else (path,)


def escape_slack_text(text: str) -> str:
    """Slack's own escaping, so text a page shows as <!channel> or <@U…> reads as written and pings nobody. Code in
    backticks or a fence stays as written: a password or a command there must arrive byte for byte."""
    return "".join(
        part if index % 2 else part.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        for index, part in enumerate(_SLACK_CODE.split(text))
    )


def build_share_message(note: str, page_text: str) -> str:
    """The note is the owner's own and stays unescaped, as review post comments do; the page's text is escaped."""
    text = escape_slack_text(page_text)
    return f"{note}\n\n{text}" if note else text


def list_share_recipients(config: Config) -> list[tuple[str, str]]:
    """(name the picker shows, Slack id) of the people review posts may mention, then the review channel."""
    channel = [(config.review_channel_name, config.review_channel_id)] if config.review_channel_id else []
    return [*config.review_mention_people, *channel]


def map_recipient_to_channel(config: Config, to: str) -> str:
    """A person or channel from the picker, or a typed #name or channel id."""
    known = dict(list_share_recipients(config))
    if to in known:
        return known[to]
    if _TYPED_CHANNEL.fullmatch(to):
        return to
    raise ShareError(f"not someone in the picker, a #channel or a channel id: {to}")


def send_share(config: Config, channel_id: str, plan: SharePlan) -> SendOutcome:
    if config.review_post_dry_run:
        return SendOutcome(DRY_RUN, None, "review_post_dry_run is on, so it was only logged")
    if plan.file is None:
        return send_to_slack(config, plan.message, channel_id=channel_id)
    return send_share_file(channel_id, plan.file, plan.message)


def list_upload_steps(channel_id: str) -> list[str]:
    """A file can be shared into a direct message only by its D… id, which the message to the person tells."""
    to_person = _PERSON_ID.fullmatch(channel_id) is not None
    return [
        "get an upload address",
        "upload the file",
        *(["send the message"] if to_person else []),
        "share the file" if to_person else "share the file with the message",
    ]


def send_share_file(channel_id: str, file: SharedFile, message: str) -> SendOutcome:
    """Each step is its own gated call; bridge itself, not the model, uploads the bytes. A step that fails stops the
    rest, and nothing is tried again without a new click."""
    steps = list_upload_steps(channel_id)

    def failed(step: int, why: str) -> SendOutcome:
        if why == NO_ANSWER and step == 3:
            why += ", so the message may have gone out; the file was not shared. Check Slack before sending again"
        elif step == 4:
            why += ". The message went out; the file did not"
        return SendOutcome(FAILED, None, f"step {step} of {len(steps)}, {steps[step - 1]}: {why}.")

    answer, why = _call(UPLOAD_URL_TOOL, {"filename": file.name, "content_length": len(file.data)})
    if answer is None:
        return failed(1, why or "no answer")
    plain = answer.replace("\\/", "/").replace("\\u0026", "&")
    url, file_id = _UPLOAD_URL.search(plain), _FILE_ID.search(plain)
    if url is None or file_id is None:
        return failed(1, "its answer held no upload address on files.slack.com and file id")
    try:
        request = urllib.request.Request(
            url.group(0),
            data=file.data,
            method="POST",
            headers={"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(file.data))},
        )
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            status = response.status
    except (OSError, ValueError) as error:
        return failed(2, f"{type(error).__name__}: {str(error)[:200]}")
    if status != 200:
        return failed(2, f"Slack answered HTTP {status}")
    share_to: dict[str, object] = {"file_id": file_id.group(0), "channel_id": channel_id, "initial_comment": message}
    if len(steps) == 4:
        sent, why = _call(SEND_TOOL, {"channel_id": channel_id, "message": message})
        if sent is None:
            return failed(3, why or "no answer")
        direct = _DIRECT_MESSAGE.search(sent.replace("\\/", "/"))
        if direct is None:
            return failed(3, "the message went out, but its answer named no direct message to share the file in")
        share_to = {"file_id": file_id.group(0), "channel_id": direct.group(1)}
    shared, why = _call(COMPLETE_UPLOAD_TOOL, share_to)
    if shared is None:
        if why == NO_ANSWER:
            return SendOutcome(POSTED_NO_LINK, None, f"{ANSWER_LOST} (step {len(steps)}, {steps[-1]})")
        return failed(len(steps), why or "no answer")
    link = SLACK_MESSAGE_LINK.search(shared.replace("\\/", "/")) or re.search(
        r"https://[\w.-]+\.slack\.com/files/[^\s\"'<>)\]\\]+", shared.replace("\\/", "/")
    )
    return SendOutcome(POSTED, link.group(0), None) if link else SendOutcome(POSTED_NO_LINK, None, None)


def _call(tool: str, tool_input: dict[str, object]) -> tuple[str | None, str | None]:
    try:
        stdout = run_approved_call(tool, tool_input)
    except OSError as error:
        return None, f"claude did not start: {type(error).__name__}"
    return read_tool_answer(stdout, tool)


def record_share(
    page: str, to: str, channel_id: str, by: str, at: int, outcome: SendOutcome, overridden: int = 0
) -> None:
    """Without the text: a sandbox card's holds its test passwords."""
    entry = {
        "at": at,
        "by": by,
        "page": page,
        "to": to,
        "channel": channel_id,
        "state": outcome.state,
        "link": outcome.link,
        "detail": outcome.detail,
        "long_tokens_overridden": overridden,
    }
    with (state_dir() / SHARES_LOG).open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


SHARE_PAGE_STYLE = """
body{font-family:var(--ds-sans,system-ui,-apple-system,"Segoe UI",sans-serif)}
form{display:grid;gap:.8rem;max-width:36rem;margin:1rem 0}
label{display:grid;gap:.25rem;font-weight:600}
select,input,button{font:inherit;font-weight:400;padding:.45rem .6rem;
border:1px solid color-mix(in srgb,currentColor 35%,transparent);
border-radius:8px;background:transparent;color:inherit}
button{justify-self:start;cursor:pointer;font-weight:600}
button:disabled{opacity:.5;cursor:default}
#share-result{min-height:1.5em;margin:0}
.share-preview{white-space:pre-wrap;word-break:break-word;font-size:.85em;padding:.8rem;border-radius:8px;
background:color-mix(in srgb,currentColor 7%,transparent)}
.share-refusal{padding:.6rem .8rem;border-radius:8px;background:rgba(200,60,40,.15)}
.share-hits code{word-break:break-all}
label.share-override{display:flex;gap:.5rem;align-items:center}
label.share-override[hidden]{display:none}
"""

SHARE_PAGE_SCRIPT = """
const form = document.getElementById("share-form");
const result = document.getElementById("share-result");
const recipient = () => form.channel.value.trim() || form.to.value;
let previewAsked = 0;
// The digest of the long-token runs the latest preview listed: a tick overrides exactly those, and others untick it.
let longTokens = form ? form.dataset.longTokens : "";
const overridden = () => (form.override.checked ? longTokens : "");
// "sending", "done" or "unknown" keep Send off whatever a preview answers later: a share goes once per page load.
let sendState = "idle";
// What goes out depends on the note and, for a file, on who gets it: the server builds it as Send would.
async function showPlan() {
  const asked = ++previewAsked;
  let answer;
  try {
    const response = await fetch("/api/share/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Bridge": "1" },
      body: JSON.stringify({
        page: form.dataset.page, to: recipient(), note: form.note.value, long_tokens: overridden(),
      }),
    });
    answer = await response.json();
  } catch (error) {
    answer = { ok: false, html: "<p>The preview did not load (" + error + "): reload the page.</p>" };
  }
  if (asked !== previewAsked) return;
  if (answer.long_tokens !== longTokens) form.override.checked = false;
  longTokens = answer.long_tokens || "";
  form.querySelector("label.share-override").hidden = !longTokens;
  document.getElementById("share-plan").innerHTML = answer.html;
  if (sendState === "idle") form.querySelector("button").disabled = !answer.ok;
}
let previewTimer = 0;
if (form) {
  for (const name of ["to", "channel", "note", "override"]) {
    form[name].addEventListener(name === "override" ? "change" : "input", () => {
      // An edit can turn one message into a file: Send waits for the preview of what is now in the form, and a
      // preview of an earlier form that answers meanwhile is dropped.
      previewAsked++;
      if (sendState === "idle") form.querySelector("button").disabled = true;
      clearTimeout(previewTimer);
      previewTimer = setTimeout(showPlan, 250);
    });
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button");
    const to = recipient();
    if (!to) { result.textContent = "Pick a colleague or a channel first."; return; }
    button.disabled = true;
    sendState = "sending";
    result.textContent = "Sending…";
    try {
      const response = await fetch("/api/share", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Bridge": "1" },
        body: JSON.stringify({
          page: form.dataset.page, digest: form.dataset.digest, to, note: form.note.value, long_tokens: overridden(),
        }),
      });
      const answer = await response.json();
      result.textContent = (answer.ok ? "" : "Not sent: ") + answer.detail;
      // ok means it went out or may have; Send stays off so it does not go twice. A reload turns it on.
      if (answer.ok) { sendState = "done"; return; }
    } catch (error) {
      // The send may have gone out with its answer lost; Send stays off so it does not go twice. A reload turns it on.
      result.textContent = "Not known whether it was sent (" + error + "): check Slack before sending again.";
      sendState = "unknown";
      return;
    }
    sendState = "idle";
    button.disabled = false;
  });
}
"""


def render_share_plan(page: SharedPage, plan: SharePlan, channel_id: str | None) -> str:
    """Exactly what Send sends, as Slack gets it: the message with its note and mentions, or the file's name and size
    with the message that goes with it."""
    refusal = f'<p class="share-refusal">Not sent as it is: {escape(plan.refusal)}.</p>' if plan.refusal else ""
    refusal += render_long_token_hits(plan)
    if plan.file is None:
        # A refused message may hold the secret, and this screen may be shared.
        shown = "" if plan.refusal else f'<div class="share-preview">{escape(plan.message)}</div>'
        return f"{refusal}<p>One message:</p>{shown}"
    steps = list_upload_steps(channel_id) if channel_id else []
    order = (
        "<p>The message goes first, then the file in the same direct message.</p>"
        if "send the message" in steps
        else "<p>The file goes with this message.</p>"
    )
    size = f"{len(plan.file.data) / 1024:,.0f} KB" if len(plan.file.data) >= 1024 else f"{len(plan.file.data)} bytes"
    # A refused page's text may hold the secret, and this screen may be shared.
    text = (
        ""
        if plan.refusal
        else f'<p>The page\'s text, as the file shows it:</p><div class="share-preview">{escape(page.text)}</div>'
    )
    return (
        f"{refusal}<p>Too long for one message, so it goes as a file: <b>{escape(plan.file.name)}</b>, {size}, the "
        f'page as ⤓ HTML downloads it.</p><p>Message:</p><div class="share-preview">{escape(plan.message)}</div>'
        f"{order}{text}"
    )


def render_long_token_hits(plan: SharePlan) -> str:
    """The long-token hits the owner may override, in context, or those they did."""
    if not plan.long_tokens:
        return ""
    hits = "".join(
        f"<li><code>…{escape(hit.before)}<b>{escape(hit.shortened)}</b>{escape(hit.after)}…</code></li>"
        for hit in plan.long_tokens
    )
    count = f"{len(plan.long_tokens)} long run{'s' if len(plan.long_tokens) != 1 else ''}"
    said = (
        f"<p>You said these {count} are file paths or links, not secrets:</p>"
        if plan.overridden
        else f"<p>The check found {count} that may be a token, and no other secret. If each is a file path or a "
        "link, tick the box above the preview to send it anyway:</p>"
    )
    return f'{said}<ul class="share-hits">{hits}</ul>'


def render_share_page(config: Config, path: str, page: SharedPage) -> str:
    """The picker for one page: who gets it, a note, and what they will get. A page that may not go out shows why,
    with no Send."""
    plan = plan_share(page, "")
    people = "".join(
        f'<option value="{escape(name)}">{escape(name)}</option>' for name, _ in config.review_mention_people
    )
    channel = (
        f'<optgroup label="Channels"><option value="{escape(config.review_channel_name)}">'
        f"{escape(config.review_channel_name)}</option></optgroup>"
        if config.review_channel_id
        else ""
    )
    dry_run = (
        "<p>review_post_dry_run is on: Send only records the share in slack-shares.log and sends nothing.</p>"
        if config.review_post_dry_run
        else ""
    )
    refused = plan.refusal is not None and not plan.long_tokens
    form = (
        f'<p class="share-refusal">This page is not shared: {escape(plan.refusal or "")}.</p>'
        if refused
        else f'<form id="share-form" data-ds-skip data-page="{escape(path)}" data-digest="{map_page_to_digest(page)}" '
        f'data-long-tokens="{plan.long_tokens_digest}">'
        '<label>To <select name="to"><option value="">Pick a colleague or a channel</option>'
        f'<optgroup label="People">{people}</optgroup>{channel}</select></label>'
        '<label>Or another channel <input name="channel" placeholder="#channel or its id, like C0123456789" '
        'autocomplete="off"></label>'
        f'<label>Note <input name="note" maxlength="300" placeholder="One line, optional" autocomplete="off"></label>'
        f'<label class="share-override"{"" if plan.long_tokens else " hidden"}><input type="checkbox" name="override">'
        "These are file paths or links, not secrets</label>"
        f'<button type="submit"{" disabled" if plan.refusal else ""}>Send</button>'
        '<div id="share-result" role="status"></div></form>'
        f"{dry_run}<p>It goes out from your Slack account, as your message.</p>"
    )
    preview = (
        ""
        if refused
        else "<h2>What they get</h2><p>Bridge refuses a page that looks like it holds a secret, but its check can miss "
        f'one: read the text before Send.</p><div id="share-plan">{render_share_plan(page, plan, None)}</div>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Share to Slack</title>'
        f"<style>{SHARE_PAGE_STYLE}</style></head><body>"
        f'<h1>Share to Slack</h1><p><a href="{escape(path)}">{escape(path)}</a></p>{form}'
        f"{preview}"
        f"<script>{SHARE_PAGE_SCRIPT}</script></body></html>"
    )
