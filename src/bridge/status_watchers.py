import json
import os
import sqlite3
import stat
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from bridge.asks import send_from_bridge
from bridge.board import Recipient
from bridge.config import Config, Watcher

MAX_FILE_BYTES = 64 * 1024
DEFAULT_STALE_AFTER_MIN = 20
SUMMARY_CHARS = 200
DETAIL_CHARS = 2000


def read_watchers(watchers: tuple[Watcher, ...], now: int) -> list[dict[str, object]]:
    return [read_watcher(w, now) for w in watchers]


def read_watcher(watcher: Watcher, now: int) -> dict[str, object]:
    """One watcher's line for the page; only the fields below ever leave the status file."""
    shown = {"name": watcher.name or watcher.path, "path": watcher.path}
    path = Path(os.path.expanduser(watcher.path))
    try:
        # Nonblocking, so a FIFO put at the path cannot hang the snapshot before fstat turns it away.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return {**shown, "state": "unreadable", "why": "status path is not a regular file"}
            raw = _read_up_to(fd, MAX_FILE_BYTES + 1)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return {**shown, "state": "missing", "why": "no status file"}
    except OSError as exc:
        return {**shown, "state": "unreadable", "why": f"status file unreadable: {exc.strerror or exc}"}
    if len(raw) > MAX_FILE_BYTES:
        return {**shown, "state": "unreadable", "why": f"status file is over {MAX_FILE_BYTES // 1024} KB"}
    try:
        status = map_json_to_status(json.loads(raw))
    except (ValueError, RecursionError) as exc:
        return {**shown, "state": "unreadable", "why": f"status file unreadable: {exc}"[:SUMMARY_CHARS]}
    name = status["name"] or shown["name"]
    last_run_at = cast(int, status["last_run_at"])
    stale_after_min = cast(int, status["stale_after_min"])
    if now - last_run_at > stale_after_min * 60_000:
        state = "stale"
    elif status["status"] == "failed":
        state = "failed"
    else:
        state = "ok"
    return {**shown, **status, "name": name, "state": state}


def find_owner_needs(watchers: tuple[Watcher, ...], now: int) -> list[dict[str, object]]:
    """A failed watcher whose job says only the owner's hands can fix it is a Needs-you card while it reads so."""
    return [
        {
            "type": "watcher",
            "path": shown["path"],
            "text": f"{shown['name']}: {shown['summary'] or 'failed'}",
            "at": shown["last_run_at"],
        }
        for shown in read_watchers(watchers, now)
        if shown["state"] == "failed" and shown.get("needs_owner")
    ]


def _read_up_to(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while size < limit and (chunk := os.read(fd, limit - size)):
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def map_json_to_status(data: object) -> dict[str, object]:
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    fields = cast(dict[str, object], data)
    status = fields.get("status")
    if status not in ("ok", "failed"):
        raise ValueError('status is neither "ok" nor "failed"')
    last_run = fields.get("last_run_utc")
    if not isinstance(last_run, str):
        raise ValueError("no last_run_utc")
    when = _parse_utc(last_run)
    if when is None:
        raise ValueError("last_run_utc is not ISO 8601")
    known_until = fields.get("known_until")
    until = _parse_utc(known_until) if isinstance(known_until, str) else None
    stale_after = fields.get("stale_after_min", DEFAULT_STALE_AFTER_MIN)
    if not isinstance(stale_after, int) or isinstance(stale_after, bool) or stale_after <= 0:
        stale_after = DEFAULT_STALE_AFTER_MIN
    name, summary, detail = fields.get("name"), fields.get("summary"), fields.get("detail")
    return {
        "name": name.strip()[:SUMMARY_CHARS] if isinstance(name, str) else "",
        "status": status,
        "last_run_at": int(when.timestamp() * 1000),
        "known_until_at": int(until.timestamp() * 1000) if until else 0,
        "stale_after_min": stale_after,
        "summary": summary.strip()[:SUMMARY_CHARS] if isinstance(summary, str) else "",
        "detail": detail.strip()[:DETAIL_CHARS] if isinstance(detail, str) else "",
        "needs_owner": fields.get("needs_owner") is True,
    }


def _parse_utc(text: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


KNOWN = "known "
"""Marks a failure with a known end: the key carries its summary, posted_at its end."""
STALE_GRACE_MS = 10 * 60_000
SLEPT_GAP_MS = 2 * 60_000
"""A longer pause between two alert rounds means the Mac slept (rounds run every 30 s)."""
SLEPT_SPANS_KEPT = 2000
_awake: dict[str, int] = {}
"""When this process last ran a round, and since when it has run without a sleep-sized gap."""
_slept_spans: list[tuple[int, int]] = []
"""(start, end) of each sleep-sized gap between rounds since this process started."""


def note_awake(now: int) -> int:
    """Since when the Mac has been awake without a gap: a watcher's job gets its turn only once the Mac is up."""
    last = _awake.get("last")
    if last is None or now - last > SLEPT_GAP_MS:
        _awake["since"] = now
        if last is not None:
            _slept_spans.append((last, now))
            del _slept_spans[:-SLEPT_SPANS_KEPT]
    _awake["last"] = now
    return _awake["since"]


def _describe_mac_sleep(since: int, now: int) -> str:
    """A host reads unreachable from a sleeping Mac, so a reader must not blame the host for the Mac's sleep."""
    slept = sum(max(0, min(now, gap_end) - max(since, gap_start)) for gap_start, gap_end in _slept_spans)
    if slept < SLEPT_GAP_MS:
        return ""
    return f" This Mac was asleep {slept // 60_000} of those {(now - since) // 60_000} min."


def alert_watchers(conn: sqlite3.Connection, config: Config, now: int) -> list[tuple[int, Recipient]]:
    """Once per spell away from ok: watcher_alert_to hears it, the assistant hears if it outlasts
    watcher_escalate_after_min, and everyone told hears when it is back. signal_posts keeps the spell, as serve
    restarts with most deploys. A message that reached nobody is not recorded, so the next round tries again.
    A failure whose file names its end (known_until) is not escalated before then, and failing again before then with
    the same summary is the same outage: no new spell."""
    # Off, every spell is forgotten: one left open would silence the next spell once alerts are back on.
    paths = {w.path for w in config.watchers} if config.watcher_alert_to else set[str]()
    for (key,) in conn.execute("SELECT key FROM signal_posts WHERE substr(key, 1, 8) = 'watcher:'").fetchall():
        if str(key).split("\n", 1)[0].removeprefix("watcher:") not in paths:
            conn.execute("DELETE FROM signal_posts WHERE key = ?", (key,))
    _forget_dismissals_of_ok_watchers(conn, config.watchers, now)
    if not config.watcher_alert_to:
        return []
    sent: list[tuple[int, Recipient]] = []
    awake_since = note_awake(now)
    for watcher in config.watchers:
        shown = read_watcher(watcher, now)
        name, state = str(shown["name"]), str(shown["state"])
        spell = f"watcher:{watcher.path}"
        row = conn.execute("SELECT posted_at FROM signal_posts WHERE key = ?", (spell,)).fetchone()
        told: dict[str, int] = {}
        known: tuple[str, int] | None = None
        for k, at in conn.execute(
            "SELECT key, posted_at FROM signal_posts WHERE substr(key, 1, ?) = ?", (len(spell) + 1, spell + "\n")
        ):
            what = str(k).split("\n", 1)[1]
            if what.startswith(KNOWN):
                known = (what, int(at))
            else:
                told[what] = int(at)
        summary = _summarize(shown)
        alert_to = watcher.alert_to or config.watcher_alert_to
        until = cast(int, shown.get("known_until_at") or 0) if state == "failed" else 0
        expected = f"{KNOWN}{' '.join(summary.split())}"
        if known and known[1] <= now:
            conn.execute("DELETE FROM signal_posts WHERE key = ?", (f"{spell}\n{known[0]}",))
            known = None
        if state == "ok":
            if row is None:
                continue
            not_ok_since = int(row[0])
            slept = _describe_mac_sleep(not_ok_since, now)
            for handle in sorted({k.split(" ", 1)[1] for k in told}):
                text = f"{name} watch is back to ok (not ok since {_clock(not_ok_since)}).{slept}"
                sent += send_from_bridge(conn, config, handle, text, now, wakes=False)
            # Only a told outage silences its flaps: one nobody heard must be told when it fails again.
            kept = f"{spell}\n{known[0]}" if known and told else ""
            conn.execute("DELETE FROM signal_posts WHERE (key = ? OR substr(key, 1, ?) = ?) AND key != ?",
                         (spell, len(spell) + 1, spell + "\n", kept))  # fmt: skip
            continue
        if known and known[0] == expected and row is None and shown.get("known_until_at") in (0, known[1]):
            continue
        if known:
            conn.execute("DELETE FROM signal_posts WHERE key = ?", (f"{spell}\n{known[0]}",))
        if row is None:
            # message_id 0: the spell's start is a mark, not a message.
            conn.execute("INSERT INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)", (spell, now))
            since = now
        else:
            since = int(row[0])
        if until > now:
            conn.execute("INSERT OR REPLACE INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)",
                         (f"{spell}\n{expected}", until))  # fmt: skip
        alert_key = f"alert {alert_to}"
        # After the Mac sleeps, every watcher reads stale until its job's next run, and launchd does not run a missed
        # interval on wake: wait one of the watcher's own stale windows of the Mac awake (at least the grace).
        grace = max(STALE_GRACE_MS, int(cast(int, shown.get("stale_after_min") or 0)) * 60_000)
        if state == "stale" and alert_key not in told and now - max(since, awake_since) < grace:
            continue
        if alert_key not in told:
            detail = f" {shown['detail']}" if state == "failed" and shown.get("detail") else ""
            back_by = f" Expected back by {_clock(until)}." if until > now else ""
            text = (
                f"{name} watch: {state}: {summary} (since {_clock(since)}).{detail}{back_by}"
                f"{_describe_mac_sleep(since, now)}"
            )
            alerted = _send_once(conn, config, f"{spell}\n{alert_key}", alert_to, text, now)
            if alerted:
                told[alert_key] = now
            sent += alerted
        escalation_key = f"escalation {config.assistant_handle}"
        due = now - since >= config.watcher_escalate_after_min * 60_000
        if escalation_key not in told and due and until <= now and alert_to != config.assistant_handle:
            who = (
                f"{alert_to} was told at {_clock(told[alert_key])}."
                if alert_key in told
                else f"{alert_to} could not be reached."
            )
            text = (
                f"{name} watch is still not ok after {(now - since) // 60_000} min: {state}: {summary} "
                f"(since {_clock(since)}). {who}{_describe_mac_sleep(since, now)}"
            )
            sent += _send_once(conn, config, f"{spell}\n{escalation_key}", config.assistant_handle, text, now)
    return sent


def _forget_dismissals_of_ok_watchers(conn: sqlite3.Connection, watchers: tuple[Watcher, ...], now: int) -> None:
    """So the same failure after a recovery shows its card again."""
    dismissed = [
        str(r[0]) for r in conn.execute("SELECT key FROM dismissed_needs WHERE substr(key, 1, 8) = 'watcher:'")
    ]
    for watcher in watchers:
        prefix = f"watcher:{watcher.path}\n"
        if any(k.startswith(prefix) for k in dismissed) and read_watcher(watcher, now)["state"] == "ok":
            conn.execute("DELETE FROM dismissed_needs WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))


def _send_once(
    conn: sqlite3.Connection, config: Config, key: str, to: str, text: str, now: int
) -> list[tuple[int, Recipient]]:
    sent = send_from_bridge(conn, config, to, text, now)
    if sent:
        conn.execute("INSERT INTO signal_posts (key, message_id, posted_at) VALUES (?, ?, ?)", (key, sent[0][0], now))
    return sent


def _summarize(shown: dict[str, object]) -> str:
    if shown["state"] == "stale":
        last_run = _clock(cast(int, shown["last_run_at"]))
        return f"last run {last_run}, over its {shown['stale_after_min']}-min limit"
    return str(shown.get("why") or shown.get("summary") or shown["state"])


def _clock(at_ms: int) -> str:
    """UTC with its Z: a clock without a zone was read as UTC when the Mac's zone was not."""
    return time.strftime("%m-%d %H:%MZ", time.gmtime(at_ms / 1000))
