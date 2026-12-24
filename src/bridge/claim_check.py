"""A done claim's state words, checked where they can be read before the claim is taken: a PR called merged against
GitHub, a bridge commit called live against the live release, a chart called applied against the evidence beside it,
a URL called ready against one GET, and a manual test against the owner's asks, each beside where it is. Only a
sentence that says it plainly is checked: one PR, commit or URL, no negation and no condition. Anything less clear,
and a dodge, passes."""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from bridge.config import guild_home, map_path_to_shown
from bridge.refs import find_ref_spans
from bridge.review_doc_check import HEDGE_RE, split_sentences

_PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_MERGED_RE = re.compile(r"\bmerged\b", re.I)
_LIVE_RE = re.compile(r"\b(?:live|deployed)\b", re.I)
_GUILD_RE = re.compile(r"\b(?:bridge|guild)\b", re.I)
_SHA_RE = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
_APPLIED_RE = re.compile(r"\b(?:applied|installed)\b", re.I)
_CHART_RE = re.compile(r"\b(?:helm|charts?)\b", re.I)
_URL_RE = re.compile(r"https?://\[?[^\s<>\"'`)\]]+\]?[^\s<>\"'`)\]]*")
_PATH_RE = re.compile(r"(?:^|[\s(:=`'\"])(?:~|\.{1,2})?/[\w.-]+|\S+\.log\b")
_RECORD_RE = re.compile(r"\b(?:helm\s+(?:status|history|list|ls|get)|gh\s+(?:run|pr|api|release))\b", re.I)
_READY_RE = re.compile(r"\bready\b", re.I)
_MANUAL_TEST_RE = re.compile(r"\bready for manual test", re.I)
_ASK_REF_RE = re.compile(r"\bQ#\d+|\bask\s*#\d+", re.I)
# Their pages answer an unsigned GET with a login or a 404, whatever the PR's or issue's state.
_SIGNED_IN_HOSTS = ("github.com", "linear.app", "slack.com")
_URL_TIMEOUT_S = 5.0
_GH_TIMEOUT_S = 15.0
# All GitHub lookups of one claim together; past it a PR is let through unverified, so an outage blocks no post.
_GH_BUDGET_S = 30.0
_MAX_URLS = 5

PrState = Callable[[str, int, float], str | None]
UrlStatus = Callable[[str], str]


def find_state_claim_problems(
    text: str,
    short_names: Mapping[str, str],
    title: str = "",
    attached: Sequence[str] = (),
    read_pr_state: PrState | None = None,
    read_live: Callable[[], str | None] | None = None,
    read_url: UrlStatus | None = None,
) -> list[str]:
    """One line per state word the text cannot back; empty when it may be posted. A post's title is one claim, read
    with its links and ask (`attached`, as URLs and "ask #N") however the title is punctuated."""
    pr_state = read_pr_state or read_pr_state_from_gh
    url_status = read_url or read_url_status
    problems: list[str] = []
    looked_up: set[str] = set()
    urls_read = 0
    deadline = time.monotonic() + _GH_BUDGET_S
    # (what was written, to read hedges from; that and what came attached, to read references from)
    claims = [(title, " ".join([title, *attached]))] if title else []
    claims += [(sentence, sentence) for sentence in split_sentences(text)]
    for said, sentence in claims:
        if HEDGE_RE.search(said):
            continue
        prs = _list_prs(sentence, short_names)
        if _MERGED_RE.search(sentence) and len(prs) == 1 and (key := f"{prs[0][1]}#{prs[0][2]}") not in looked_up:
            looked_up.add(key)
            ref, repo, number = prs[0]
            left = deadline - time.monotonic()
            state = pr_state(repo, number, min(_GH_TIMEOUT_S, left)) if left > 0 else None
            if state is None:
                print(f"bridge: {ref} not verified: GitHub did not answer in time", file=sys.stderr)
            elif state != "MERGED":
                problems.append(f"{ref} is called merged, but GitHub says {state} (gh pr view)")
        shas = _SHA_RE.findall(sentence)
        if _LIVE_RE.search(sentence) and _GUILD_RE.search(sentence) and len(shas) == 1:
            live = (read_live or read_live_sha)()
            if live is not None and not _same_commit(shas[0], live):
                problems.append(
                    f"{shas[0]} is called live or deployed, but the live release is {live} "
                    f"({map_path_to_shown(live_release_link())})"
                )
        if _APPLIED_RE.search(sentence) and _CHART_RE.search(sentence) and not _names_record(sentence):
            problems.append(
                f"'{_shorten(sentence)}' calls a chart applied or installed with nothing to check it by: put the "
                "helm status or history, the gh run, a log path or a URL in the same sentence"
            )
        urls = [url.rstrip(".,;:!?") for url in _URL_RE.findall(sentence)]
        if _READY_RE.search(sentence) and len(urls) == 1 and not _is_signed_in_host(urls[0]) and urls_read < _MAX_URLS:
            urls_read += 1
            if (status := url_status(urls[0])) != "200":
                problems.append(f"{urls[0]} is called ready, but answered {status} to one GET just now")
    tested = [claim for said, claim in claims if _MANUAL_TEST_RE.search(said) and not HEDGE_RE.search(said)]
    if tested and not any(_ASK_REF_RE.search(claim) for _, claim in claims):
        problems.append(
            "'ready for manual test' names none of the owner's asks it covers: list each as Q#N or ask #N with "
            "where it is (a URL or a path)"
        )
    if tested:
        lines = [claims[0][1]] if title else []
        problems.extend(
            f"'{_shorten(line)}' names an ask with no place to test it: add the URL or path where it is, on that line"
            for line in lines + text.splitlines()
            if _ASK_REF_RE.search(line) and not (_URL_RE.search(line) or _PATH_RE.search(line))
        )
    return problems


def find_reproduced_without_log(claim: str) -> bool:
    """A claim that says REPRODUCED and names no file or URL a verifier could open."""
    return "REPRODUCED" in claim and not any(re.match(r"[(\"'`]*(/|~/|\./|https?://)", t) for t in claim.split())


def map_problems_to_refusal(problems: list[str]) -> str:
    return (
        "bridge: a state word carries where it was read, and this claim does not match it:\n"
        + "\n".join(f"- {p}" for p in problems)
        + "\nSay what the record says (or what is still pending), then claim again."
    )


def _list_prs(sentence: str, short_names: Mapping[str, str]) -> list[tuple[str, str, int]]:
    """(as written, owner/repo, number) of each PR, once per PR however it is spelled."""
    found: dict[str, tuple[str, str, int]] = {}
    for m in _PR_URL_RE.finditer(sentence):
        found.setdefault(
            f"{m.group(1)}#{m.group(2)}".lower(), (f"{m.group(1)}#{m.group(2)}", m.group(1), int(m.group(2)))
        )
    for written, ref in find_ref_spans(sentence, (), short_names):
        if ref.startswith("pr:"):
            repo, _, number = ref.removeprefix("pr:").partition("#")
            found.setdefault(f"{repo}#{number}".lower(), (written, repo, int(number)))
    return list(found.values())


def _is_signed_in_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in _SIGNED_IN_HOSTS)


def _names_record(sentence: str) -> bool:
    return bool(_URL_RE.search(sentence) or _PATH_RE.search(sentence) or _RECORD_RE.search(sentence))


def _same_commit(claimed: str, live: str) -> bool:
    n = min(len(claimed), len(live))
    return claimed[:n].lower() == live[:n].lower()


def _shorten(line: str, chars: int = 80) -> str:
    words = " ".join(line.split())
    return words if len(words) <= chars else words[: chars - 1] + "…"


def read_pr_state_from_gh(repo: str, number: int, timeout_s: float) -> str | None:
    """GitHub's state of the PR; None when gh cannot tell, so the claim is let through unverified."""
    try:
        done = subprocess.run(
            ["gh", "pr", "view", str(number), "-R", repo, "--json", "state"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout_s, check=False,
        )  # fmt: skip
        return str(json.loads(done.stdout)["state"]) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def live_release_link() -> Path:
    return (guild_home() or Path.home() / ".local/share/bridge") / "current"


def read_live_sha() -> str | None:
    """The commit of the live release, from the name deploy.sh gives its folder (<time>-<sha>); None without one."""
    try:
        target = os.readlink(live_release_link())
    except OSError:
        return None
    sha = Path(target).parent.name.rpartition("-")[2]
    return sha if _SHA_RE.fullmatch(sha) else None


def read_url_status(url: str) -> str:
    try:
        request = urllib.request.Request(url, method="GET", headers={"User-Agent": "bridge-claim-check"})
        with urllib.request.urlopen(request, timeout=_URL_TIMEOUT_S) as response:
            return str(response.status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return f"nothing ({reason if isinstance(reason, str) else type(reason).__name__})"
