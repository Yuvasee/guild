"""A team tab that runs Codex CLI instead of Claude Code: told apart by its hooks' transcript, and reached when idle by
`codex queue`, which starts a turn without a keystroke."""

import hashlib
import json
import os
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from bridge.db import map_ms_to_local_time
from bridge.tabinput import TypeResult

CODEX = "codex"
CODEX_LAUNCHER_ENV = "BRIDGE_LAUNCHER"
"""Set by the script that starts a Codex tab: the tab's restore command reruns it."""
CODEX_INTERRUPT = "Interrupt"
"""Codex runs it instead of Stop when Esc ends the turn."""
AGENT_SHELL_MARKS = ("CODEX_THREAD_ID", "CLAUDECODE")
"""Codex and Claude Code set these in their tool shells; a tab's own Codex has neither (its launcher unsets them)."""
QUEUE_TIMEOUT_S = 30
CODEX_WORKER_EFFORTS = {"opus": "high", "sonnet": "medium", "haiku": "low"}
"""`guild worker --model` to a Codex worker's reasoning effort; its model is the one in its home's config."""
CODEX_UNPINNED_RESUME = " codex resume "
"""In a closed worker's resume line only when its launcher's pin was missing."""
CODEX_RESUME_PROMPT = "[bridge] This tab was reopened. Read bridge inbox and go on with your task."
IDLE_POLL_S = 2


def map_transcript_to_agent(transcript_path: str | None) -> str | None:
    """Codex's hooks name its rollout file, $CODEX_HOME/sessions/Y/M/D/rollout-<time>-<id>.jsonl; None leaves the
    instance's agent as it was."""
    return CODEX if map_transcript_to_codex_home(transcript_path) is not None else None


def is_nested_codex_hook(transcript_path: str | None, env: Mapping[str, str]) -> bool:
    """A `codex exec` run from an agent's shell inherits its CLAUDE_PID, so its hooks would pass for that agent's."""
    return any(mark in env for mark in AGENT_SHELL_MARKS) and map_transcript_to_codex_home(transcript_path) is not None


def map_transcript_to_codex_home(transcript_path: str | None) -> Path | None:
    if not transcript_path:
        return None
    path = Path(transcript_path)
    if not path.name.startswith("rollout-") or len(path.parents) < 5 or path.parents[3].name != "sessions":
        return None
    return path.parents[4]


def is_codex_subagent_rollout(transcript_path: str | None, session_id: str | None) -> bool:
    """Codex runs a subagent's hooks with its tab's session id but the subagent's own rollout, and names the subagent
    only for some kinds of them."""
    if transcript_path is None or map_transcript_to_codex_home(transcript_path) is None:
        return False
    return session_id is not None and not Path(transcript_path).stem.endswith(f"-{session_id}")


def queue_codex_message(codex_home: Path, thread_id: str, text: str) -> str | None:
    """None once Codex took it; else what went wrong. The queue lives in the Codex home the tab runs with."""
    try:
        done = subprocess.run(
            ["codex", "queue", "--thread", thread_id, "--message", text],
            env=_codex_env(codex_home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=QUEUE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return None if done.returncode == 0 else (done.stderr or done.stdout).strip() or f"exit {done.returncode}"


def _codex_env(codex_home: Path) -> dict[str, str]:
    return {**os.environ, "CODEX_HOME": str(codex_home)}


def queue_when_idle(
    is_idle: Callable[[], bool],
    still_wanted: Callable[[], bool],
    claim: Callable[[], bool],
    release: Callable[[], None],
    send: Callable[[], str | None],
    on_error: Callable[[str], None],
    wait_s: int,
) -> TypeResult:
    """As typing does, waits for the turn to end: a busy tab gets the message from its next tool hook, sooner than a
    queued one, which Codex holds until the turn is over."""
    deadline = time.time() + wait_s
    while still_wanted():
        if is_idle():
            if not claim():
                return "unwanted"
            error = send()
            if error is None:
                return "typed"
            release()
            on_error(error)
            return "failed"
        if time.time() >= deadline:
            return "timeout"
        time.sleep(IDLE_POLL_S)
    return "unwanted"


def write_worker_launcher(launchers_dir: Path, codex_home: Path, effort: str | None) -> Path:
    """A Codex worker's tab runs this, and its restore pin reruns it as `<it> resume <thread>`: the effort stays in
    it, since resuming takes none. The model is never passed: Codex reads it, and the effort when `effort` is None,
    from the home's config. Named by content, as worker settings files are."""
    flags = shlex.join(
        [
            "--no-daemon", "--dangerously-bypass-hook-trust", "--dangerously-bypass-approvals-and-sandbox",
            "--disable", "multi_agent", "-c", "check_for_update_on_startup=false",
            *(["-c", f"model_reasoning_effort={effort}"] if effort else []),
        ]
    )  # fmt: skip
    # Codex runs SessionStart only at a first prompt, and until then bridge knows no thread to queue mail to.
    # guild worker checked the folder is the owner's. Codex keys trust by the resolved path, and on codex-cli 0.167 a
    # dotted projects."<path>".trust_level override left the prompt up where this inline table did not.
    script = f"""#!/bin/bash
set -euo pipefail
unset {" ".join(AGENT_SHELL_MARKS)}
export CLAUDE_PID=$$ {CODEX_LAUNCHER_ENV}="$0" CODEX_HOME={shlex.quote(str(codex_home))}
trust="projects={{\\"$(pwd -P)\\"={{trust_level=\\"trusted\\"}}}}"
if [ "${{1:-}}" = resume ] && [ -n "${{2:-}}" ]; then
  exec codex {flags} -c "$trust" resume "$2" {shlex.quote(CODEX_RESUME_PROMPT)}
fi
exec codex {flags} -c "$trust" "$@"
"""
    path = launchers_dir / f"codex-{hashlib.sha256(script.encode()).hexdigest()[:16]}.sh"
    if not path.exists():
        launchers_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(script, encoding="utf-8")
        tmp.chmod(0o755)
        tmp.replace(path)
    return path


ROLLOUT_TAIL_BYTES = 256 * 1024
USAGE_ROLLOUTS_READ = 5
_RATE_LIMITS_MARK = b'"rate_limits"'
_TURN_EVENT_MARKS = (b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"token_usage_record"')
_TURN_ENDS = ("task_complete", "turn_aborted")
STREAM_CUT = "stream disconnected"
"""How the error of a turn cut by a lost connection starts. A usage limit, a full context or a login needs more than a
resume."""
_INCOMPLETE_ANSWER = "Incomplete response returned"
"""The same start, but the model's side ended the answer, as a content filter does."""


@dataclass(frozen=True)
class CodexUsage:
    at_ms: int
    windows: tuple[tuple[int, float, int | None], ...]
    """(window minutes, used percent, resets at epoch ms) per limit window, shortest first."""
    reached: str | None


def read_codex_usage(homes: Sequence[Path]) -> CodexUsage | None:
    """The account's limits as Codex last saw them, in the newest rollout of any of these homes: every turn writes them,
    so they are as fresh as the account's last turn, and reading them asks nobody."""
    found = [usage for home in homes if (usage := _read_home_usage(home)) is not None]
    return max(found, key=lambda u: u.at_ms, default=None)


def _read_home_usage(home: Path) -> CodexUsage | None:
    # A resumed thread keeps writing to the rollout filed under the day it began, so recency is by mtime, not folder.
    try:
        rollouts = sorted((home / "sessions").glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    for path in reversed(rollouts[-USAGE_ROLLOUTS_READ:]):
        if (usage := _read_rollout_usage(path)) is not None:
            return usage
    return None


def _read_rollout_tail(path: Path) -> list[bytes]:
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - ROLLOUT_TAIL_BYTES))
            return f.read().splitlines()
    except OSError:
        return []


def _map_event_to_ms(event: dict[str, Any]) -> int:
    return int(datetime.fromisoformat(str(event["timestamp"]).replace("Z", "+00:00")).timestamp() * 1000)


@dataclass(frozen=True)
class CodexTurnEnd:
    at_ms: int
    is_stream_cut: bool
    """Cut by a lost connection: a resume can go on from there."""
    answered_at: int | None
    """The model's newest answer before the end."""


def read_turn_end(path: Path) -> CodexTurnEnd | None:
    """The thread's last turn's end; None while one runs, or when the rollout's tail shows neither."""
    end: CodexTurnEnd | None = None
    for line in reversed(_read_rollout_tail(path)):
        if not any(mark in line for mark in _TURN_EVENT_MARKS):
            continue
        try:
            event = cast(dict[str, Any], json.loads(line))
            if end is not None:
                if event["type"] == "token_usage_record":
                    return replace(end, answered_at=_map_event_to_ms(event))
                continue
            kind = event["payload"].get("type") if event["type"] == "event_msg" else None
            if kind == "task_started":
                return None
            if kind in _TURN_ENDS:
                error = cast(dict[str, object], event["payload"].get("error") or {})
                message = str(error.get("message"))
                is_stream_cut = message.startswith(STREAM_CUT) and _INCOMPLETE_ANSWER not in message
                end = CodexTurnEnd(_map_event_to_ms(event), is_stream_cut, None)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return end


def _read_rollout_usage(path: Path) -> CodexUsage | None:
    for line in reversed(_read_rollout_tail(path)):
        if _RATE_LIMITS_MARK not in line:
            continue
        try:
            event = cast(dict[str, Any], json.loads(line))
            limits = cast(dict[str, Any], event["payload"]["rate_limits"])
            at_ms = _map_event_to_ms(event)
            windows = [_map_limit_to_window(w) for w in (limits.get("primary"), limits.get("secondary")) if w]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        reached = limits.get("rate_limit_reached_type")
        return CodexUsage(at_ms, tuple(sorted(windows)), str(reached) if reached else None)
    return None


def _map_limit_to_window(limit: dict[str, Any]) -> tuple[int, float, int | None]:
    resets = limit.get("resets_at")
    return int(limit["window_minutes"]), float(limit["used_percent"]), int(resets) * 1000 if resets else None


def convert_usage_to_day_line(usage: CodexUsage | None, now: int) -> str:
    if usage is None:
        return "Codex account: no usage seen (no rollout with limits in codex_usage_homes)"
    parts = [
        f"{used:.0f}% of {_convert_minutes_to_window(minutes)} used"
        + (f", resets {map_ms_to_local_time(resets, '%a %H:%M')}" if resets else "")
        for minutes, used, resets in usage.windows
    ] or ["no limit window reported"]
    reached = f"LIMIT REACHED ({usage.reached}); " if usage.reached else ""
    age = max(0, now - usage.at_ms) // 60_000
    seen = f"{age}m" if age < 60 else f"{age // 60}h{age % 60:02d}m"
    return f"Codex account: {reached}{'; '.join(parts)} (seen {seen} ago)"


def _convert_minutes_to_window(minutes: int) -> str:
    if minutes == 10080:
        return "the week"
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"
