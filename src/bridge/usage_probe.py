# pyright: basic
"""Reads what one machine knows of its subscriptions: standard library only, so a worker host runs it as
`python3 -I -S -` over ssh and the Mac imports it. Prints one JSON line when run.

Reads only the statusline's usage log, Claude's project transcripts and Codex's session files: no credentials.
"""

import glob
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta

DAYS = 7
SEEN_WINDOW_MS = 24 * 3_600_000
LOG_TAIL_BYTES = 8 * 1024 * 1024
USAGE_LOG = "~/.guild/usage-by-tab.tsv"
CLAUDE_PROJECTS = "~/.claude/projects"
CODEX_HOMES = ("~/.codex",)


def parse_usage_log(text: str, now_ms: int) -> list[dict[str, object]]:
    """Rows of the last 24 h from the statusline's log: time, session id, week %, reset, and an account id on newer
    lines. An older line has no account column, so its account is empty."""
    rows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        try:
            at_ms = int(datetime.fromisoformat(parts[0].replace("Z", "+00:00")).timestamp() * 1000)
            week_pct = float(parts[2])
        except ValueError:
            continue
        if now_ms - at_ms > SEEN_WINDOW_MS:
            continue
        rows.append(
            {
                "at": at_ms,
                "session": parts[1],
                "week_pct": week_pct,
                "reset": parts[3],
                "account": parts[4].strip() if len(parts) > 4 else "",
            }
        )
    return rows


def read_usage_log(path: str, now_ms: int) -> list[dict[str, object]]:
    path = os.path.expanduser(path)
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - LOG_TAIL_BYTES))
            tail = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return []
    # A tail cut starts mid-line; that line fails to parse and is skipped.
    return parse_usage_log(tail, now_ms)


def _day(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%d")


CLAUDE_COUNTS = (
    ("input", "input_tokens"),
    ("output", "output_tokens"),
    ("cache_write", "cache_creation_input_tokens"),
    ("cache_read", "cache_read_input_tokens"),
)


def count_claude_tokens(root: str, now_ms: int) -> dict[str, dict[str, int]]:
    """Tokens per UTC day over the last DAYS days from assistant `usage`, each message once: a transcript repeats the
    message when a session resumes or forks, so it is keyed by message id and request id. A message streamed in rows
    keeps the largest of each count (an early row can carry a placeholder), and a row with no id is counted as it is."""
    since = datetime.fromtimestamp(now_ms / 1000, UTC) - timedelta(days=DAYS)
    keyed = {}
    unkeyed = []
    for path in glob.glob(os.path.join(os.path.expanduser(root), "**", "*.jsonl"), recursive=True):
        try:
            if datetime.fromtimestamp(os.path.getmtime(path), UTC) < since:
                continue
            with open(path, errors="ignore") as f:
                for line in f:
                    if '"usage"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                        message = row.get("message") or {}
                        usage = message.get("usage")
                        when = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00"))
                    except (ValueError, AttributeError):
                        continue
                    if not isinstance(usage, dict) or when < since:
                        continue
                    counts = {name: usage.get(key) or 0 for name, key in CLAUDE_COUNTS}
                    if message.get("id") is None:
                        unkeyed.append((_day(when), counts))
                        continue
                    key = (message["id"], row.get("requestId"))
                    day, kept = keyed.setdefault(key, (_day(when), counts))
                    for name, count in counts.items():
                        kept[name] = max(kept[name], count)
        except OSError:
            continue
    by_day = {}
    for day, counts in [*keyed.values(), *unkeyed]:
        total = by_day.setdefault(day, {name: 0 for name, _ in CLAUDE_COUNTS})
        for name, count in counts.items():
            total[name] += count
    return by_day


CODEX_COUNTS = (("total", "total_tokens"), ("input", "input_tokens"), ("output", "output_tokens"))


def count_codex_tokens(homes: tuple[str, ...] | list[str], now_ms: int) -> dict[str, dict[str, int]] | None:
    """Tokens per UTC day (total, input, output) from Codex session files, or None when no file carries a count. A file
    keeps running totals, so a day gets their growth, and an event repeated in a file adds nothing."""
    since = datetime.fromtimestamp(now_ms / 1000, UTC) - timedelta(days=DAYS)
    by_day = {}
    found = False
    for home in homes:
        for path in glob.glob(os.path.join(os.path.expanduser(home), "sessions", "*", "*", "*", "rollout-*.jsonl")):
            try:
                if datetime.fromtimestamp(os.path.getmtime(path), UTC) < since:
                    continue
                before = {name: 0 for name, _ in CODEX_COUNTS}
                with open(path, errors="ignore") as f:
                    for line in f:
                        if '"token_count"' not in line:
                            continue
                        try:
                            event = json.loads(line)
                            used = event["payload"]["info"]["total_token_usage"]
                            now = {name: int(used.get(key) or 0) for name, key in CODEX_COUNTS}
                            when = datetime.fromisoformat(str(event["timestamp"]).replace("Z", "+00:00"))
                        except (ValueError, KeyError, TypeError, AttributeError):
                            continue
                        found = True
                        if now["total"] > before["total"] and when >= since:
                            day = by_day.setdefault(_day(when), {name: 0 for name, _ in CODEX_COUNTS})
                            for name in day:
                                day[name] += max(0, now[name] - before[name])
                        before = {name: max(before[name], now[name]) for name in before}
            except OSError:
                continue
    return by_day if found else None


def collect_usage(
    now_ms: int, count_tokens: bool = True, usage_log: str = USAGE_LOG, codex_homes: tuple[str, ...] = CODEX_HOMES
) -> dict[str, object]:
    """The token counts take seconds of reading, so a caller that has recent ones asks for the log alone."""
    usage = {"now": now_ms, "log": read_usage_log(usage_log, now_ms)}
    if count_tokens:
        usage["claude_tokens"] = count_claude_tokens(CLAUDE_PROJECTS, now_ms)
        usage["codex_tokens"] = count_codex_tokens(codex_homes, now_ms)
    return usage


if __name__ == "__main__":
    # Run from stdin: a line `COUNT_TOKENS = False` before it skips the token counts, and
    # `CODEX_HOMES_OVERRIDE = [...]` names other Codex homes.
    sys.stdout.write(
        json.dumps(
            collect_usage(
                int(time.time() * 1000),
                globals().get("COUNT_TOKENS", True),
                codex_homes=globals().get("CODEX_HOMES_OVERRIDE", CODEX_HOMES),
            )
        )
    )
