"""Sharing a served page with a colleague or a channel in Slack: the page's text as one message, sent from the owner's
account by the same sender as review posts. The owner's click on Send is the OK."""

import hashlib
import json
import re
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from bridge.classifier import find_secret_kinds
from bridge.config import Config, state_dir
from bridge.page_check import BLOCK_TAGS
from bridge.page_download import LOCAL_HOSTS
from bridge.review_post import DRY_RUN, SendOutcome, send_to_slack
from bridge.sandbox_card import SandboxCard, map_card_to_slack_text

SHARE_MAX_CHARS = 4000
"""Page text one message carries; with a note it stays under the 5000 characters Slack takes in one message."""
SHARES_LOG = "slack-shares.log"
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
class SharedPage:
    text: str
    test_logins: tuple[str, ...] = ()
    """Sandbox test users and passwords the secret check lets through: only a pr-<number> sandbox card has them."""
    refusal: str | None = None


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


def find_share_refusal(page: SharedPage, message: str) -> str | None:
    """Why the message may not go out, or None."""
    if page.refusal is not None:
        return page.refusal
    if len(message) > SHARE_MAX_CHARS:
        return (
            f"the message is {len(message):,} characters as sent, with Slack's escaping and the note, and one Slack "
            f"message holds {SHARE_MAX_CHARS:,}; sending it as a file is not built yet, so download it with ⤓ HTML "
            "and attach it by hand"
        )
    scanned = _CONTENT_DIGEST.sub("sha256:", message)
    for value in page.test_logins:
        scanned = scanned.replace(f"`{value}`", "``")
    found = find_secret_kinds(scanned)
    if not found:
        return None
    where = "; ".join(f"{place}: what looks like {kind}" for place, kind in found[:3])
    more = f" and {len(found) - 3} more lines" if len(found) > 3 else ""
    return f"a page with a secret is never shared: {where}{more}"


def map_text_to_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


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


def send_share(config: Config, channel_id: str, message: str) -> SendOutcome:
    if config.review_post_dry_run:
        return SendOutcome(DRY_RUN, None, "review_post_dry_run is on, so it was only logged")
    return send_to_slack(config, message, channel_id=channel_id)


def record_share(page: str, to: str, channel_id: str, by: str, at: int, outcome: SendOutcome) -> None:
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
"""

SHARE_PAGE_SCRIPT = """
const form = document.getElementById("share-form");
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const result = document.getElementById("share-result");
  const button = form.querySelector("button");
  const to = form.channel.value.trim() || form.to.value;
  if (!to) { result.textContent = "Pick a colleague or a channel first."; return; }
  button.disabled = true;
  result.textContent = "Sending…";
  try {
    const response = await fetch("/api/share", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Bridge": "1" },
      body: JSON.stringify({ page: form.dataset.page, digest: form.dataset.digest, to, note: form.note.value }),
    });
    const answer = await response.json();
    result.textContent = (answer.ok ? "" : "Not sent: ") + answer.detail;
    // ok means it went out or may have; Send stays off so it does not go twice. A reload turns it on.
    if (answer.ok) return;
  } catch (error) {
    // The send may have gone out with its answer lost; Send stays off so it does not go twice. A reload turns it on.
    result.textContent = "Not known whether it was sent (" + error + "): check Slack before sending again.";
    return;
  }
  button.disabled = false;
});
"""


def render_share_page(config: Config, path: str, page: SharedPage) -> str:
    """The picker for one page: who gets it, a note, and the text they will read. A page that may not go out shows why,
    with no Send."""
    refusal = find_share_refusal(page, build_share_message("", page.text))
    digest = map_text_to_digest(page.text)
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
    form = (
        f'<p class="share-refusal">This page is not shared: {escape(refusal)}.</p>'
        if refusal
        else f'<form id="share-form" data-ds-skip data-page="{escape(path)}" data-digest="{digest}">'
        '<label>To <select name="to"><option value="">Pick a colleague or a channel</option>'
        f'<optgroup label="People">{people}</optgroup>{channel}</select></label>'
        '<label>Or another channel <input name="channel" placeholder="#channel or its id, like C0123456789" '
        'autocomplete="off"></label>'
        f'<label>Note <input name="note" maxlength="300" placeholder="One line, optional" autocomplete="off"></label>'
        '<button type="submit">Send</button><div id="share-result" role="status"></div></form>'
        f"{dry_run}<p>It goes out from your Slack account, as your message.</p>"
    )
    # A refused page's text may hold the secret, and this screen may be shared.
    preview = (
        ""
        if refusal
        else "<h2>What they get</h2><p>Bridge refuses a page that looks like it holds a secret, but its check can miss "
        f'one: read the text before Send.</p><div class="share-preview">{escape(page.text)}</div>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Share to Slack</title>'
        f"<style>{SHARE_PAGE_STYLE}</style></head><body>"
        f'<h1>Share to Slack</h1><p><a href="{escape(path)}">{escape(path)}</a></p>{form}'
        f"{preview}"
        f"<script>{SHARE_PAGE_SCRIPT}</script></body></html>"
    )
