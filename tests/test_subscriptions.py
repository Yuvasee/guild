from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from bridge import serve
from bridge.codex import CodexUsage
from bridge.config import Config, Remote, Subscription, map_table_to_subscription
from bridge.subscriptions import map_usage_to_subscriptions

NOW = int(datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp() * 1000)
HOUR = 3_600_000
SUBSCRIPTIONS = (
    Subscription(label="Claude A", kind="claude", account="acct-a", plan="Max"),
    Subscription(label="Claude B", kind="claude", account="acct-b"),
    Subscription(label="Codex", kind="codex", plan="Pro"),
)


def log_row(session: str, hours_ago: float, pct: float, account: str) -> dict[str, object]:
    return {
        "at": NOW - int(hours_ago * HOUR),
        "session": session,
        "week_pct": pct,
        "reset": "Wed 02:00",
        "account": account,
    }


def test_each_claude_subscription_takes_its_latest_percent_and_lists_machines_and_tabs() -> None:
    machines = {
        "laptop": {"log": [log_row("s-1", 3, 60, "acct-a"), log_row("s-2", 1, 68, "acct-a"), log_row("s-3", 2, 5, "")]},
        "box": {"log": [log_row("s-9", 0.5, 70, "acct-a"), log_row("s-8", 2, 12, "acct-b")]},
    }

    result = map_usage_to_subscriptions(SUBSCRIPTIONS, machines, None, {"s-2": "Kiln tab"}, NOW)

    first, second, codex = cast(list[dict[str, object]], result["items"])
    assert (first["label"], first["plan"], first["week_pct"], first["resets"]) == ("Claude A", "Max", 70.0, "Wed 02:00")
    assert first["machines"] == [
        {"machine": "box", "tabs": ["s-9"]},
        {"machine": "laptop", "tabs": ["Kiln tab", "s-1"]},
    ]
    assert first["last_seen"] == NOW - HOUR // 2
    assert (second["week_pct"], second["machines"]) == (12.0, [{"machine": "box", "tabs": ["s-8"]}])
    assert (codex["week_pct"], codex["machines"], codex["last_seen"]) == (None, [], None)


def test_an_account_not_seen_for_a_week_is_unknown() -> None:
    machines = {"laptop": {"log": [log_row("s-1", 24 * 8, 90, "acct-a")]}}

    first = cast(list[dict[str, object]], map_usage_to_subscriptions(SUBSCRIPTIONS, machines, None, {}, NOW)["items"])[
        0
    ]

    assert first["week_pct"] is None and first["resets"] is None


def test_codex_week_comes_from_its_weekly_window() -> None:
    usage = CodexUsage(at_ms=NOW - HOUR, windows=((300, 20.0, None), (10080, 12.0, NOW + 5 * HOUR)), reached=None)

    codex = cast(list[dict[str, object]], map_usage_to_subscriptions(SUBSCRIPTIONS, {}, usage, {}, NOW)["items"])[2]

    assert (codex["week_pct"], codex["resets_at"], codex["machines"]) == (
        12.0,
        NOW + 5 * HOUR,
        [{"machine": "laptop", "tabs": []}],
    )


def test_tokens_are_per_machine_over_the_last_seven_days_with_output_and_parts_and_unknown_codex_stays_none() -> None:
    machines: dict[str, dict[str, object]] = {
        "laptop": {
            "claude_tokens": {"2026-12-10": {"input": 1, "output": 2, "cache_write": 3, "cache_read": 4}},
            "codex_tokens": {"2026-12-09": {"total": 50, "input": 45, "output": 5}},
        },
        "box": {"claude_tokens": {}, "codex_tokens": None},
        "bare": {"log": []},
    }

    result = map_usage_to_subscriptions(SUBSCRIPTIONS, machines, None, {}, NOW)

    days = cast(list[str], result["days"])
    assert days[0] == "2026-12-04" and days[-1] == "2026-12-10" and len(days) == 7
    laptop, box, bare = cast(list[dict[str, list[dict[str, object]] | None]], result["tokens"])
    claude, codex = laptop["claude"], laptop["codex"]
    assert claude is not None and codex is not None
    assert claude[6] == {"total": 10, "out": 2, "parts": {"input": 1, "cache write": 3, "cache read": 4}}
    assert claude[0] == {"total": 0, "out": 0, "parts": {"input": 0, "cache write": 0, "cache read": 0}}
    assert codex[5] == {"total": 50, "out": 5, "parts": {"input": 45}}
    assert box["codex"] is None and box["claude"] is not None
    assert bare["claude"] is None and bare["codex"] is None, "a host with no counts is unknown, not zero"


@pytest.mark.parametrize(
    "table",
    [{"label": "x", "kind": "claude"}, {"label": "", "kind": "codex"}, {"label": "x", "kind": "other"}],
)
def test_a_subscription_needs_a_label_and_a_known_kind_and_a_claude_one_an_account(table: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="subscriptions"):
        map_table_to_subscription(table)


def test_a_usage_round_counts_tokens_every_ten_minutes_and_a_silent_host_keeps_its_last_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    asked: list[tuple[str, bool]] = []
    host_answers: list[dict[str, object] | None] = [
        {"log": [], "claude_tokens": {"d": 1}},
        None,
        {"log": [], "claude_tokens": {"d": 2}},
    ]

    def local(count_tokens: bool, homes: Sequence[str]) -> dict[str, object]:
        asked.append(("laptop", count_tokens))
        return {"log": [], "claude_tokens": {"d": 5}} if count_tokens else {"log": ["fresh"]}

    def host(remote: Remote, count_tokens: bool) -> dict[str, object] | None:
        asked.append((remote.name, count_tokens))
        return host_answers.pop(0)

    monkeypatch.setattr(serve, "collect_local_usage", local)
    monkeypatch.setattr(serve, "collect_remote_usage", host)
    state = serve.DashboardState(Config(remotes=(Remote(name="devbox", ssh="devbox"),)))

    for second in (1_000_000, 1_000_060, 1_000_601):
        state.collect_usage_once(second * 1000)
        if second == 1_000_060:
            usage = state._usage  # pyright: ignore[reportPrivateUsage]
            assert usage["laptop"] == {"log": ["fresh"], "claude_tokens": {"d": 5}}
            assert usage["devbox"] == {"log": [], "claude_tokens": {"d": 1}}

    assert asked == [
        ("laptop", True),
        ("devbox", True),
        ("laptop", False),
        ("devbox", False),
        ("laptop", True),
        ("devbox", True),
    ]
    assert state._usage["devbox"] == {"log": [], "claude_tokens": {"d": 2}}  # pyright: ignore[reportPrivateUsage]
