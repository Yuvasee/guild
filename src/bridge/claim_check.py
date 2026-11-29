"""A done claim's state words, checked where they can be read before the claim is taken: a PR called merged against
GitHub, a bridge commit called live against the live release, a chart called applied against the evidence on its
line, a URL called ready against one GET, and a manual test against the owner's asks it covers. Obvious forms only:
a claim worded to dodge these is not chased."""

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

from bridge.refs import find_ref_spans

_PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_MERGED_RE = re.compile(r"\bmerged\b", re.I)
_LIVE_RE = re.compile(r"\b(?:live|deployed)\b", re.I)
_GUILD_RE = re.compile(r"\b(?:bridge|guild)\b", re.I)
_SHA_RE = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
_APPLIED_RE = re.compile(r"\b(?:applied|installed)\b", re.I)
_CHART_RE = re.compile(r"\b(?:helm|charts?)\b", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")
_PATH_RE = re.compile(r"(?:^|[\s(:=`'\"])(?:~|\.{1,2})?/[\w.-]+|\S+\.log\b")
_RECORD_RE = re.compile(r"\b(?:helm\s+(?:status|history|list|ls|get)|gh\s+(?:run|pr|api|release))\b", re.I)
_READY_RE = re.compile(r"\bready\b", re.I)
_MANUAL_TEST_RE = re.compile(r"\bready for manual test", re.I)
_ASK_REF_RE = re.compile(r"\bQ#\d+|\bask\s*#\d+", re.I)
_NEGATION_RE = re.compile(
    r"(?:(?:\b(?:not|never|no longer)|n't)(?:\s+\w+)?|\b(?:once|until|unless|when|after|before|if|will be|to be)"
    r"(?:\s+\S+){0,3})\s*$",
    re.I,
)
_SENTENCE_RE = re.compile(r"(?<=[;.!?])\s+")
_CLAUSE_RE = re.compile(r"(?<=,)\s+")
# Their pages answer an unsigned GET with a login or a 404, whatever the PR's or issue's state.
_SIGNED_IN_HOSTS = ("github.com", "linear.app", "slack.com")
_URL_TIMEOUT_S = 5.0
_GH_TIMEOUT_S = 15.0
_MAX_URLS = 5

PrState = Callable[[str, int], str]
UrlStatus = Callable[[str], str]


def find_state_claim_problems(
    text: str,
    short_names: Mapping[str, str],
    read_pr_state: PrState | None = None,
    read_live: Callable[[], str | None] | None = None,
    read_url: UrlStatus | None = None,
) -> list[str]:
    """One line per state word the text cannot back; empty when it may be posted."""
    pr_state = read_pr_state or read_pr_state_from_gh
    url_status = read_url or read_url_status
    problems: list[str] = []
    urls_read = 0
    lines = text.splitlines()
    looked_up: set[str] = set()
    for line in lines:
        for clause, sentence in _list_clauses(line):
            if _says(_MERGED_RE, clause if _MERGED_RE.search(clause) else sentence):
                for ref, repo, number in _list_prs(clause, short_names):
                    if ref.lower() in looked_up:
                        continue
                    looked_up.add(ref.lower())
                    if (state := pr_state(repo, number)) != "MERGED":
                        problems.append(f"{ref} is called merged, but GitHub says {state} (gh pr view)")
            if _GUILD_RE.search(sentence) and (sha := _find_sha_called_live(clause)):
                live = (read_live or read_live_sha)()
                if live is not None and not _same_commit(sha, live):
                    problems.append(
                        f"{sha} is called live or deployed, but the live release is {live} "
                        "(~/.local/share/bridge/current)"
                    )
        if _says(_APPLIED_RE, line) and _CHART_RE.search(line) and not _names_record(line):
            problems.append(
                f"'{_shorten(line)}' calls a chart applied or installed with nothing to check it by: put the helm "
                "status or history, the gh run, a log path or a URL on the same line"
            )
        if _says(_READY_RE, line):
            for url in _list_open_urls(line):
                if urls_read >= _MAX_URLS:
                    break
                urls_read += 1
                status = url_status(url)
                if status != "200":
                    problems.append(f"{url} is called ready, but answered {status} to one GET just now")
    if any(_says(_MANUAL_TEST_RE, line) for line in lines):
        problems.extend(_find_manual_test_problems(lines))
    return problems


def map_problems_to_refusal(problems: list[str]) -> str:
    return (
        "bridge: a state word carries where it was read, and this claim does not match it:\n"
        + "\n".join(f"- {p}" for p in problems)
        + "\nSay what the record says (or what is still pending), then claim again."
    )


def _find_manual_test_problems(lines: list[str]) -> list[str]:
    asked = [line for line in lines if _ASK_REF_RE.search(line)]
    if not asked:
        return [
            "'ready for manual test' names none of the owner's asks it covers: list each as Q#N or ask #N with "
            "where it is (a URL or a path)"
        ]
    return [
        f"'{_shorten(line)}' names an ask with no place to test it: add the URL or path where it is"
        for line in asked
        if not (_URL_RE.search(line) or _PATH_RE.search(line))
    ]


def _says(word: re.Pattern[str], line: str) -> bool:
    return any(not _NEGATION_RE.search(line[: m.start()]) for m in word.finditer(line))


def _list_clauses(line: str) -> list[tuple[str, str]]:
    """(clause, its sentence): a state word in a PR's own clause is its; with none there, its sentence's is."""
    return [(clause, sentence) for sentence in _SENTENCE_RE.split(line) for clause in _CLAUSE_RE.split(sentence)]


def _find_sha_called_live(clause: str) -> str | None:
    """The commit nearest an unnegated live or deployed: "a9d4726 is live (was f895d42)" calls a9d4726 live."""
    shas = list(_SHA_RE.finditer(clause))
    for word in _LIVE_RE.finditer(clause):
        if shas and not _NEGATION_RE.search(clause[: word.start()]):
            start, end = word.span()
            return min(shas, key=lambda sha: max(sha.start() - end, start - sha.end())).group(0)
    return None


def _list_prs(line: str, short_names: Mapping[str, str]) -> list[tuple[str, str, int]]:
    found: dict[str, tuple[str, str, int]] = {}
    for m in _PR_URL_RE.finditer(line):
        found.setdefault(
            f"{m.group(1)}#{m.group(2)}".lower(), (f"{m.group(1)}#{m.group(2)}", m.group(1), int(m.group(2)))
        )
    for written, ref in find_ref_spans(line, (), short_names):
        if ref.startswith("pr:"):
            repo, _, number = ref.removeprefix("pr:").partition("#")
            found.setdefault(f"{repo}#{number}".lower(), (written, repo, int(number)))
    return list(found.values())


def _list_open_urls(line: str) -> list[str]:
    urls = [url.rstrip(".,;:!?") for url in _URL_RE.findall(line)]
    return [url for url in urls if not _is_signed_in_host(url)]


def _is_signed_in_host(url: str) -> bool:
    host = url.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0].lower()
    return any(host == h or host.endswith("." + h) for h in _SIGNED_IN_HOSTS)


def _names_record(line: str) -> bool:
    return bool(_URL_RE.search(line) or _PATH_RE.search(line) or _RECORD_RE.search(line))


def _same_commit(claimed: str, live: str) -> bool:
    n = min(len(claimed), len(live))
    return claimed[:n].lower() == live[:n].lower()


def _shorten(line: str, chars: int = 80) -> str:
    words = " ".join(line.split())
    return words if len(words) <= chars else words[: chars - 1] + "…"


def read_pr_state_from_gh(repo: str, number: int) -> str:
    try:
        done = subprocess.run(
            ["gh", "pr", "view", str(number), "-R", repo, "--json", "state"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=_GH_TIMEOUT_S, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"nothing (gh failed: {type(exc).__name__})"
    if done.returncode != 0:
        return f"nothing (gh failed: {(done.stderr.strip().splitlines() or ['no output'])[-1][:160]})"
    try:
        return str(json.loads(done.stdout)["state"])
    except (ValueError, KeyError, TypeError):
        return f"nothing readable ({done.stdout.strip()[:80]})"


def read_live_sha() -> str | None:
    """The commit of the live release, from the name deploy.sh gives its folder (<time>-<sha>); None without one."""
    try:
        target = os.readlink(Path.home() / ".local/share/bridge/current")
    except OSError:
        return None
    name = Path(target).parent.name
    sha = name.rpartition("-")[2]
    return sha if _SHA_RE.fullmatch(sha) else None


def read_url_status(url: str) -> str:
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "bridge-claim-check"})
    try:
        with urllib.request.urlopen(request, timeout=_URL_TIMEOUT_S) as response:
            return str(response.status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return f"nothing ({type(reason).__name__ if not isinstance(reason, str) else reason})"
