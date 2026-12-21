import json
from datetime import UTC, datetime
from pathlib import Path

from bridge import usage_probe

NOW = int(datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp() * 1000)


def test_log_lines_with_and_without_an_account_column_are_read_and_old_ones_dropped() -> None:
    text = "\n".join(
        [
            "2026-12-10T11:00:00Z\tsess-old-style\t41\tWed 02:00",
            "2026-12-10T11:30:00Z\tsess-new-style\t68\tWed 02:00\tacct-one",
            "2026-12-08T11:30:00Z\tsess-too-old\t10\tWed 02:00\tacct-one",
            "cut line from a tail that began mid-line",
            "2026-12-10T11:31:00Z\tsess-bad-pct\tnot-a-number\tWed 02:00\tacct-one",
        ]
    )

    rows = usage_probe.parse_usage_log(text, NOW)

    assert [(r["session"], r["week_pct"], r["reset"], r["account"]) for r in rows] == [
        ("sess-old-style", 41.0, "Wed 02:00", ""),
        ("sess-new-style", 68.0, "Wed 02:00", "acct-one"),
    ]


def test_a_missing_log_gives_no_rows(tmp_path: Path) -> None:
    assert usage_probe.read_usage_log(str(tmp_path / "none.tsv"), NOW) == []


def write_transcript(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")


def message(message_id: str, request_id: str, stamp: str, output: int) -> dict[str, object]:
    usage = {
        "input_tokens": 10,
        "output_tokens": output,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 1000,
    }
    return {"timestamp": stamp, "requestId": request_id, "message": {"id": message_id, "usage": usage}}


def test_claude_tokens_count_a_message_once_even_when_two_transcripts_repeat_it(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    first = message("msg-1", "req-1", "2026-12-10T10:00:00Z", 5)
    write_transcript(root / "a" / "one.jsonl", [first, message("msg-2", "req-2", "2026-12-09T23:59:00Z", 7)])
    # A resumed session copies earlier messages into its own file.
    write_transcript(root / "b" / "two.jsonl", [first, message("msg-1", "req-other", "2026-12-10T10:01:00Z", 5)])
    write_transcript(root / "c" / "none.jsonl", [{"timestamp": "2026-12-10T10:00:00Z", "message": {"id": "x"}}])

    days = usage_probe.count_claude_tokens(str(root), NOW)

    # msg-1/req-1 once, msg-1/req-other is another request, msg-2 falls on the day before.
    assert days["2026-12-10"] == {"input": 20, "output": 10, "cache_write": 200, "cache_read": 2000}
    assert days["2026-12-09"] == {"input": 10, "output": 7, "cache_write": 100, "cache_read": 1000}


def codex_event(stamp: str, total: int) -> dict[str, object]:
    info = {
        "total_token_usage": {"total_tokens": total, "input_tokens": total - total // 10, "output_tokens": total // 10}
    }
    return {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "info": info}}


def test_codex_tokens_are_the_growth_of_a_files_running_total_and_unknown_without_counts(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    rollout = home / "sessions" / "2026" / "12" / "10" / "rollout-a.jsonl"
    write_transcript(
        rollout,
        [
            codex_event("2026-12-09T23:00:00Z", 100),
            codex_event("2026-12-10T01:00:00Z", 250),
            codex_event("2026-12-10T01:00:01Z", 250),
            {"timestamp": "2026-12-10T01:00:02Z", "payload": {"type": "token_count", "info": None}},
            codex_event("2026-12-10T02:00:00Z", 400),
        ],
    )

    assert usage_probe.count_codex_tokens([str(home)], NOW) == {
        "2026-12-09": {"total": 100, "input": 90, "output": 10},
        "2026-12-10": {"total": 300, "input": 270, "output": 30},
    }
    assert usage_probe.count_codex_tokens([str(tmp_path / "empty")], NOW) is None


def test_a_message_streamed_in_rows_keeps_its_largest_counts_and_rows_without_an_id_each_count(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    placeholder = message("msg-1", "req-1", "2026-12-10T10:00:00Z", 1)
    final = message("msg-1", "req-1", "2026-12-10T10:00:05Z", 90)
    no_id: dict[str, object] = {
        "timestamp": "2026-12-10T10:01:00Z",
        "message": {"usage": {"input_tokens": 7, "output_tokens": 3}},
    }
    write_transcript(root / "a" / "one.jsonl", [placeholder, final, no_id, no_id])

    days = usage_probe.count_claude_tokens(str(root), NOW)

    assert days["2026-12-10"] == {"input": 24, "output": 96, "cache_write": 100, "cache_read": 1000}
