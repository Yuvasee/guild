"""A team tab that runs Codex CLI instead of Claude Code: told apart by its hooks' transcript, and reached when idle by
`codex queue`, which starts a turn without a keystroke."""

import os
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from bridge.tabinput import TypeResult

CODEX = "codex"
CODEX_LAUNCHER_ENV = "BRIDGE_LAUNCHER"
"""Set by the script that starts a Codex tab: the tab's restore command reruns it."""
CODEX_INTERRUPT = "Interrupt"
"""Codex runs it instead of Stop when Esc ends the turn."""
AGENT_SHELL_MARKS = ("CODEX_THREAD_ID", "CLAUDECODE")
"""Codex and Claude Code set these in their tool shells; a tab's own Codex has neither (its launcher unsets them)."""
QUEUE_TIMEOUT_S = 30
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
