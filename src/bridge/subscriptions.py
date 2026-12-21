"""The page's subscription limits and token use: what each machine's usage probe saw, mapped to the page's shape."""

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import cast

from bridge.codex import CodexUsage
from bridge.config import Subscription, UsageHost, Watcher
from bridge.status_watchers import read_watcher
from bridge.usage_probe import DAYS

LOCAL_MACHINE = "laptop"
WEEK_MINUTES = 7 * 24 * 60
WEEK_MS = 7 * 24 * 3_600_000
TABS_SHOWN = 6
LIMITS_USED_UP = "used up"


def read_tab_names_by_session(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        """SELECT c.conversation_id, s.tab_name FROM conversations c
        JOIN instances i ON i.instance_id = c.instance_id JOIN surfaces s ON s.surface = i.surface
        WHERE s.tab_name IS NOT NULL AND s.tab_name != ''"""
    ).fetchall()
    return {str(session): str(name) for session, name in rows}


def _tab_label(session: str, tab_names: Mapping[str, str]) -> str:
    return tab_names.get(session) or session[:8]


def _map_log_to_claude_item(
    subscription: Subscription, machines: Mapping[str, Mapping[str, object]], tab_names: Mapping[str, str], now: int
) -> dict[str, object]:
    seen: list[tuple[int, str, dict[str, object]]] = []
    for machine, probe in machines.items():
        for row in cast(list[dict[str, object]], probe.get("log") or []):
            if row.get("account") == subscription.account:
                seen.append((cast(int, row["at"]), machine, row))
    latest = max(seen, key=lambda found: found[0], default=None)
    fresh = latest is not None and now - latest[0] <= WEEK_MS
    tabs_by_machine: dict[str, dict[str, None]] = {}
    for _, machine, row in sorted(seen, key=lambda found: found[0], reverse=True):
        tabs_by_machine.setdefault(machine, {})[_tab_label(str(row["session"]), tab_names)] = None
    return {
        "label": subscription.label,
        "kind": "claude",
        "plan": subscription.plan,
        "week_pct": latest[2]["week_pct"] if fresh and latest else None,
        "resets": latest[2]["reset"] if fresh and latest else None,
        "resets_at": None,
        "machines": [{"machine": m, "tabs": list(tabs)[:TABS_SHOWN]} for m, tabs in tabs_by_machine.items()],
        "last_seen": latest[0] if latest else None,
    }


def _map_usage_to_codex_item(subscription: Subscription, usage: CodexUsage | None, now: int) -> dict[str, object]:
    week = next((w for w in usage.windows if w[0] == WEEK_MINUTES), None) if usage else None
    seen = usage is not None and now - usage.at_ms <= 24 * 3_600_000
    return {
        "label": subscription.label,
        "kind": "codex",
        "plan": subscription.plan,
        "week_pct": week[1] if week else None,
        "resets": None,
        "resets_at": week[2] if week else None,
        "machines": [{"machine": LOCAL_MACHINE, "tabs": []}] if seen else [],
        "last_seen": usage.at_ms if usage else None,
    }


def _map_host_to_item(host: UsageHost, now: int) -> dict[str, object]:
    """A host whose tokens belong to no known account: its week is unknown, its status comes from its status file."""
    shown = read_watcher(Watcher(path=host.status_file, name=host.label or host.name), now)
    summary = str(shown.get("summary") or shown.get("why") or shown["state"])
    last_run = shown.get("last_run_at")
    return {
        "label": host.label or host.name,
        "kind": "host",
        "plan": "",
        "week_pct": None,
        "resets": None,
        "resets_at": None,
        "machines": [],
        "status": summary,
        "last_seen": last_run if isinstance(last_run, int) else None,
        "limit_reached": shown["state"] != "stale" and LIMITS_USED_UP in summary.lower(),
        "chip": f"{host.name} limit reached",
    }


def _map_days_to_cells(
    days: Mapping[str, object] | None, dates: Sequence[str], parts: Sequence[tuple[str, str]]
) -> list[dict[str, object]] | None:
    """A day as its total, its output and the other parts for a tooltip. None: the machine cannot tell.
    parts: (name in the probe's day, label shown)."""
    if days is None:
        return None
    cells: list[dict[str, object]] = []
    for date in dates:
        day = cast(Mapping[str, int], days.get(date) or {})
        total = day["total"] if "total" in day else sum(day.values())
        cells.append(
            {"total": total, "out": day.get("output", 0), "parts": {label: day.get(name, 0) for name, label in parts}}
        )
    return cells


CLAUDE_PARTS = (("input", "input"), ("cache_write", "cache write"), ("cache_read", "cache read"))
CODEX_PARTS = (("input", "input"),)


def map_usage_to_subscriptions(
    subscriptions: Sequence[Subscription],
    machines: Mapping[str, Mapping[str, object]],
    codex_usage: CodexUsage | None,
    tab_names: Mapping[str, str],
    now: int,
    hosts: Sequence[UsageHost] = (),
) -> dict[str, object]:
    """machines: the probe's answer per machine name; a machine not heard from is left out, not shown as zero."""
    items = [
        _map_log_to_claude_item(s, machines, tab_names, now)
        if s.kind == "claude"
        else _map_usage_to_codex_item(s, codex_usage, now)
        for s in subscriptions
    ] + [_map_host_to_item(h, now) for h in hosts if h.status_file]
    today = datetime.fromtimestamp(now / 1000, UTC).date()
    dates = [(today - timedelta(days=back)).isoformat() for back in range(DAYS - 1, -1, -1)]
    return {
        "items": items,
        "days": dates,
        "tokens": [
            {
                "machine": machine,
                "claude": _map_days_to_cells(
                    cast("dict[str, object] | None", probe.get("claude_tokens")), dates, CLAUDE_PARTS
                ),
                "codex": _map_days_to_cells(
                    cast("dict[str, object] | None", probe.get("codex_tokens")), dates, CODEX_PARTS
                ),
            }
            for machine, probe in machines.items()
        ],
    }
