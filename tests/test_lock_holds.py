import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

import pytest
from test_loop_stalls import told_to
from test_reviews import CONFIG, add_session, setup_pr
from test_stall_guard import FAILURES, GUARDED

from bridge import db, reviews, serve
from bridge.errlog import REPEAT_WITHIN_S, RepeatedErrors, map_errors_log_to_entries
from bridge.feed import record_failed_delivery
from bridge.review_notices import send_to_handle
from bridge.serve import LOOP_LOOK_EVERY_MS, DashboardState

START_S = 1_900_000_000.0


class Steps:
    """Records, for each step called, which transaction it ran in: 0 for none open."""

    def __init__(self) -> None:
        self.transactions_opened = 0
        self.current_transaction = 0
        self.ran: list[tuple[str, int]] = []

    def numbered_transaction(self, real: Callable[..., Any]) -> Callable[..., Any]:
        @contextmanager
        def transaction(conn: sqlite3.Connection, *args: Any, **kwargs: Any) -> Generator[sqlite3.Connection]:
            with real(conn, *args, **kwargs) as inside:
                self.transactions_opened += 1
                self.current_transaction = self.transactions_opened
                try:
                    yield inside
                finally:
                    self.current_transaction = 0

        return transaction

    def fake_step(self, name: str, result: object = None) -> Callable[..., object]:
        def run(*_args: object, **_kwargs: object) -> object:
            self.ran.append((name, self.current_transaction))
            return result

        return run


@contextmanager
def replaced(module: ModuleType, **names: object) -> Generator[None]:
    with ExitStack() as stack:
        for name, value in names.items():
            stack.enter_context(mock.patch.object(module, name, value))
        yield


REVIEW_STEPS = [
    "record_tab_parents",
    "classify_pending_comments",
    "prune_marks",
    "log_unclassified_comments",
    "store_merge_blocks",
    "take_comment_wakes",
    "tell_ready_to_merge",
    "tell_review_waits",
    "tell_open_gates",
    "tell_stale_list",
    "tell_stale_drafts",
    "tell_aged_drafts",
    "tell_bot_waits",
    "tell_issue_missing",
    "tell_overlaps",
    "tell_bot_round_cap",
]


def test_a_review_round_commits_after_each_step_so_a_hook_never_waits_on_the_whole_round(tmp_path: Path) -> None:
    """One transaction held all fifteen steps; under load that was 34 s, and a hook gives up after about 1.2 s."""
    conn = setup_pr(tmp_path)
    steps = Steps()
    wakes = {name: [(n, mock.sentinel.tab)] for n, name in enumerate(REVIEW_STEPS) if name.startswith(("take", "tell"))}
    with (
        mock.patch.object(reviews, "read_github"),
        mock.patch.object(reviews, "transaction", steps.numbered_transaction(reviews.transaction)),
        replaced(reviews, **{name: steps.fake_step(name, wakes.get(name)) for name in REVIEW_STEPS}),
    ):
        sent = reviews.poll_review_queue(conn, CONFIG, 1_000, None, scanned_from=500)
    assert [name for name, _ in steps.ran] == REVIEW_STEPS, "same order as before"
    held = dict(steps.ran)
    assert all(held.values()), "every step still writes inside a transaction"
    assert held["classify_pending_comments"] == held["prune_marks"], "the marks go with the classification they serve"
    others = [number for name, number in steps.ran if name != "prune_marks"]
    assert len(set(others)) == len(others), "no two other steps share a hold"
    assert sent == [wake for name in REVIEW_STEPS for wake in wakes.get(name, [])], "every step's wakes, in order"


def test_a_notice_step_that_raises_fails_the_round_after_the_other_steps_with_their_wakes(
    tmp_path: Path,
) -> None:
    """Its earlier neighbours have committed their notices, so their wakes must still be returned to be typed in."""
    conn = setup_pr(tmp_path)
    steps = Steps()
    names = {name: steps.fake_step(name, [(n, mock.sentinel.tab)]) for n, name in enumerate(REVIEW_STEPS)}
    names["tell_open_gates"] = mock.Mock(side_effect=sqlite3.OperationalError("database is locked"))
    with (
        mock.patch.object(reviews, "read_github"),
        replaced(reviews, **names),
        mock.patch.object(reviews, "log_error") as logged,
        pytest.raises(reviews.ReviewNoticesFailed) as failed,
    ):
        reviews.poll_review_queue(conn, CONFIG, 1_000, None, scanned_from=500)
    told = REVIEW_STEPS[REVIEW_STEPS.index("take_comment_wakes") :]
    assert [n for n, _ in failed.value.wakes] == [REVIEW_STEPS.index(n) for n in told if n != "tell_open_gates"]
    assert str(failed.value) == "tell_open_gates: database is locked"
    assert logged.call_args[0][0] == "review notices tell_open_gates"
    assert "database is locked" in logged.call_args[0][1]


def test_serve_delivers_the_wakes_of_a_round_whose_notice_step_failed_and_counts_the_poll_as_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_pr(tmp_path).close()
    wakes = [(7, mock.sentinel.tab)]
    failed = reviews.ReviewNoticesFailed(wakes, "tell_open_gates: database is locked")
    with (
        mock.patch("bridge.serve.db_path", return_value=tmp_path / "t.db"),
        mock.patch("bridge.serve.poll_review_queue", side_effect=failed),
        mock.patch("bridge.serve.run_auto_merge", return_value=[]),
        mock.patch("bridge.serve.settle_unfinished_choices", return_value=[]),
        mock.patch("bridge.serve.probe_sandboxes"),
        mock.patch.object(DashboardState, "_advance_reviews") as advanced,
        mock.patch.object(DashboardState, "_follow_spell") as followed,
    ):
        state = DashboardState(GUARDED)
        state.poll_reviews_once()
    assert advanced.call_args[0][1] == wakes
    assert followed.call_args_list[0][0][1:] == ("tell_open_gates: database is locked", serve.POLL_FAILING)
    assert "review queue poll failed: tell_open_gates: database is locked" in capsys.readouterr().out, "stall guard"


def test_a_maintenance_round_commits_after_each_step_and_reads_stuck_deliveries_outside_any(tmp_path: Path) -> None:
    setup_pr(tmp_path).close()
    steps = Steps()
    writes = [
        "end_instances",
        "flag_overdue",
        "release_dead_typing_claims",
        "take_delivery_retries",
        "take_ripe_batches",
        "take_new_undelivered_tabs",
    ]
    with (
        mock.patch("bridge.serve.db_path", return_value=tmp_path / "t.db"),
        mock.patch.object(serve, "transaction", steps.numbered_transaction(serve.transaction)),
        replaced(serve, **{name: steps.fake_step(name, []) for name in [*writes, "find_stuck_deliveries"]}),
        mock.patch.multiple(
            serve,
            find_dead_instances=mock.DEFAULT,
            spawn_typers=mock.DEFAULT,
            spawn_queued_retries=mock.DEFAULT,
            prune_typer_locks=mock.DEFAULT,
            prune_rewake_marks=mock.DEFAULT,
        ),
        mock.patch.object(DashboardState, "_maybe_reconcile"),
        mock.patch.object(DashboardState, "_alert_watchers"),
        mock.patch.object(DashboardState, "_reload_batch_settings"),
    ):
        DashboardState(GUARDED).maintain_once()
    assert [name for name, _ in steps.ran] == [*writes, "find_stuck_deliveries"]
    held = [number for _, number in steps.ran]
    assert all(held[:-1]) and len(set(held[:-1])) == len(writes), "each write step in its own transaction"
    assert held[-1] == 0, "a read takes no write lock"


def test_a_retry_picked_by_the_maintenance_round_is_typed_even_when_a_later_step_raises(tmp_path: Path) -> None:
    """The pick is committed and holds the retry off for 2 min, so its typer must start in the same round."""
    conn = setup_pr(tmp_path)
    with db.transaction(conn):
        add_session(conn, "conv-a", "alex")
        message_id, _ = send_to_handle(conn, "alex", "please look", 1_000)
        record_failed_delivery(conn, message_id, "conv-a", 1_000)
    conn.close()
    with (
        mock.patch("bridge.serve.db_path", return_value=tmp_path / "t.db"),
        mock.patch("bridge.serve.now_ms", return_value=1_000 + 700_000),
        mock.patch(
            "bridge.serve.take_new_undelivered_tabs", side_effect=sqlite3.OperationalError("database is locked")
        ),
        mock.patch("bridge.serve.find_dead_instances", return_value=[]),
        mock.patch("bridge.serve.spawn_typers") as spawned,
        mock.patch.object(DashboardState, "_maybe_reconcile"),
        mock.patch.object(DashboardState, "_reload_batch_settings"),
        pytest.raises(sqlite3.OperationalError),
    ):
        DashboardState(GUARDED).maintain_once()
    retried = [message for call in spawned.call_args_list for message, _ in call.args[0]]
    assert message_id in retried, "the round still fails, but the picked retry is typed"
    with db.connect(tmp_path / "t.db") as conn:
        retried_at = conn.execute(
            "SELECT delivery_retried_at FROM message_recipients WHERE message_id = ?", (message_id,)
        )
        assert retried_at.fetchone()[0] == 1_000 + 700_000, "committed: the next round leaves it for 2 min"


def test_serve_waits_out_a_long_hold_as_a_typed_command_does(tmp_path: Path) -> None:
    with (
        mock.patch("bridge.serve.db_path", return_value=tmp_path / "t.db"),
        DashboardState(GUARDED)._connection() as conn,  # pyright: ignore[reportPrivateUsage]
    ):
        waits_ms = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    assert waits_ms == db.CLI_LOCK_WAIT_MS > db.CLI_BUSY_TIMEOUT_MS


def _stamp(at_s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at_s))


def _log_error_at(path: Path, at_s: float, context: str, last_line: str) -> None:
    with path.open("a") as f:
        f.write(f"{_stamp(at_s)} {context}\nTraceback (most recent call last):\n  File 'x.py'\n{last_line}\n")


DB_LOCKED_ERROR = "sqlite3.OperationalError: database is locked"


def take_errors(errors: RepeatedErrors, now_s: float) -> list[tuple[str, str]]:
    return [(found.context, found.error) for found in errors.take(now_s)]


def test_an_entry_is_its_local_time_context_and_last_line() -> None:
    text = (
        f"{_stamp(START_S)} hook Stop\nTraceback\n  File 'x'\n{DB_LOCKED_ERROR}\n\n{_stamp(START_S + 5)} agterm\nslow\n"
    )
    assert map_errors_log_to_entries(text) == [
        (START_S, "hook Stop", DB_LOCKED_ERROR),
        (START_S + 5, "agterm", "slow"),
    ]


def test_one_contexts_error_three_times_within_ten_minutes_is_due_until_told_and_again_after_ten_quiet(
    tmp_path: Path,
) -> None:
    log = tmp_path / "errors.log"
    _log_error_at(log, START_S - 3600, "hook Stop", DB_LOCKED_ERROR)
    errors = RepeatedErrors(log)
    hook = ("hook Stop", DB_LOCKED_ERROR)
    _log_error_at(log, START_S, *hook)
    _log_error_at(log, START_S + 60, *hook)
    _log_error_at(log, START_S + 60, "maintain_forever", DB_LOCKED_ERROR)
    assert take_errors(errors, START_S + 61) == [], "two, and the one from before the first look does not count"
    _log_error_at(log, START_S + 500, *hook)
    assert take_errors(errors, START_S + 501) == [hook]
    [due] = errors.take(START_S + 1500)
    assert due.seen_at == [START_S, START_S + 60, START_S + 500], "not told yet: still due, however late"
    due.told = True
    for at in (START_S + 900, START_S + 1000, START_S + 1100):
        _log_error_at(log, at, *hook)
    assert take_errors(errors, START_S + 1502) == [], "the same burst, still coming"
    quiet_until = START_S + 1100 + REPEAT_WITHIN_S
    for at in (quiet_until + 1, quiet_until + 2, quiet_until + 3):
        _log_error_at(log, at, *hook)
    assert take_errors(errors, quiet_until + 3) == [hook], "after ten quiet minutes it is a new burst"


@pytest.mark.parametrize("logged_at", [(0, 300, 599), (0, 280, 560), (0, 300, 600, 900)])
def test_three_entries_within_ten_minutes_are_told_once_when_looked_at_every_minute(
    tmp_path: Path, logged_at: tuple[int, ...]
) -> None:
    log = tmp_path / "errors.log"
    log.write_text("")
    errors = RepeatedErrors(log)
    pending = list(logged_at)
    told: list[float] = []
    for look in range(0, 1800, 60):
        while pending and pending[0] <= look:
            _log_error_at(log, START_S + pending.pop(0), "maintain_forever", DB_LOCKED_ERROR)
        for found in errors.take(START_S + look):
            found.told = True
            told.append(look)
    assert told == [600], "read at the first look after the third entry, and told once"


def test_a_line_still_being_written_waits_for_its_end_and_a_log_started_over_is_read_from_its_start(
    tmp_path: Path,
) -> None:
    log = tmp_path / "errors.log"
    log.write_text("")
    errors = RepeatedErrors(log)
    _log_error_at(log, START_S, "a", DB_LOCKED_ERROR)
    _log_error_at(log, START_S + 1, "a", DB_LOCKED_ERROR)
    with log.open("a") as f:
        f.write(f"{_stamp(START_S + 2)} a")
    assert take_errors(errors, START_S + 3) == [], "the third entry's first line has no end yet"
    with log.open("a") as f:
        f.write(f"\nTraceback\n{DB_LOCKED_ERROR}\n")
    assert take_errors(errors, START_S + 3) == [("a", DB_LOCKED_ERROR)]
    log.write_text("")
    for at in range(3):
        _log_error_at(log, START_S + 4 + at, "b", "OSError: disk full")
    assert take_errors(errors, START_S + 7) == [("a", DB_LOCKED_ERROR), ("b", "OSError: disk full")]


@pytest.mark.parametrize("on", [True, False])
def test_a_repeated_error_reaches_whoever_hears_bridges_failures_once_and_only_when_switched_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    conn = setup_pr(tmp_path)
    with db.transaction(conn):
        add_session(conn, "ops-c", FAILURES)
    conn.close()
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    log = tmp_path / "errors.log"
    now = {"ms": int(START_S * 1000)}
    with (
        mock.patch("bridge.serve.db_path", return_value=tmp_path / "t.db"),
        mock.patch("bridge.serve.now_ms", side_effect=lambda: now["ms"]),
        mock.patch("bridge.serve.spawn_typed_delivery"),
        mock.patch("bridge.serve.time.sleep"),
    ):
        state = DashboardState(replace(GUARDED, tell_repeated_errors=on))
        state._wake.counted_from = lambda: 0  # pyright: ignore[reportPrivateUsage]
        for at in range(3):
            _log_error_at(log, START_S + at, "hook PostToolUse", DB_LOCKED_ERROR)
        for _ in range(3):
            now["ms"] += LOOP_LOOK_EVERY_MS
            state._rest("read_tree_forever", 10)  # pyright: ignore[reportPrivateUsage]
    expected = (
        "bridge: errors.log has the same error 3 times within 10 min, from hook PostToolUse: "
        f"{DB_LOCKED_ERROR}. bridge says it again only after 10 min without it."
    )
    assert told_to(tmp_path, FAILURES) == ([expected] if on else [])
