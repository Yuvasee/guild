"""What a closed worker left running on this machine: detached processes and simulators it booted."""

import json
import os
import signal
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from bridge.drivers import map_iso_to_ms, read_new_entries
from bridge.hooks import list_command_words
from bridge.procinfo import ProcessRow, pid_alive, process_start_ms

TERM_WAIT_S = 5
_SIMCTL_TIMEOUT_S = 30
_LABEL_MAX_CHARS = 80


@dataclass(frozen=True)
class StartedProcess:
    pid: int
    start_ms: int | None
    command: str


@dataclass(frozen=True)
class BootedSimulator:
    udid: str
    name: str
    booted_at_ms: int


def find_process_trees(rows: list[ProcessRow], roots: list[ProcessRow]) -> list[StartedProcess]:
    """Read before the tab closes: a child whose parent died is re-parented and no longer leads to its root."""
    children: dict[int, list[ProcessRow]] = {}
    for row in rows:
        children.setdefault(row.ppid, []).append(row)
    found: dict[int, StartedProcess] = {}
    queue = list(roots)
    while queue:
        row = queue.pop(0)
        if row.pid in found or row.pid == os.getpid():
            continue
        found[row.pid] = StartedProcess(row.pid, process_start_ms(row.pid), row.command)
        queue.extend(children.get(row.pid, []))
    return list(found.values())


def stop_processes(processes: list[StartedProcess]) -> list[str]:
    """SIGTERM, then SIGKILL what is still there after TERM_WAIT_S. One line per process signalled."""
    signalled = [p for p in processes if _is_same_process(p) and _send_signal(p.pid, signal.SIGTERM)]
    deadline = time.monotonic() + TERM_WAIT_S
    running = signalled
    while running and time.monotonic() < deadline:
        time.sleep(0.1)
        running = [p for p in running if _is_same_process(p)]
    killed = {p.pid for p in running if _send_signal(p.pid, signal.SIGKILL)}
    return [
        f"stopped process {p.pid}{' (SIGKILL)' if p.pid in killed else ''}: {p.command[:_LABEL_MAX_CHARS]}"
        for p in signalled
    ]


def _is_same_process(process: StartedProcess) -> bool:
    return pid_alive(process.pid) and process_start_ms(process.pid) == process.start_ms


def _send_signal(pid: int, sig: signal.Signals) -> bool:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def is_simulator_boot_command(command: str) -> bool:
    for words in list_command_words(command):
        lowered = [w.casefold() for w in words]
        names = [os.path.basename(w) for w in lowered]
        if names[:1] == ["xcrun"]:
            names, lowered = names[1:], lowered[1:]
        if names[:2] == ["simctl", "boot"] or (names[:2] == ["simctl", "bootstatus"] and "-b" in lowered):
            return True
        if names[:1] == ["open"] and any("simulator" in w for w in names[1:]):
            return True
        if "expo" in names[:2] and ("run:ios" in lowered or ("start" in lowered and {"--ios", "-i"} & set(lowered))):
            return True
    return False


def has_booted_simulator(transcripts: Iterable[Path], at_ms: int) -> bool:
    for transcript in transcripts:
        for path in (transcript, *sorted(transcript.with_suffix("").glob("subagents/*.jsonl"))):
            try:
                entries = read_new_entries(path, -1, at_ms, first_scan_bytes=path.stat().st_size)
            except OSError:
                continue
            if any(is_simulator_boot_command(command) for command, _ in entries.commands):
                return True
    return False


def list_booted_simulators() -> list[BootedSimulator] | None:
    done = _run_simctl("list", "devices", "booted", "-j")
    if done is None or done.returncode != 0:
        return None
    try:
        runtimes = json.loads(done.stdout)["devices"].values()
        return [
            BootedSimulator(str(d["udid"]), str(d["name"]), booted_at_ms)
            for devices in runtimes
            for d in devices
            if d.get("state") == "Booted" and (booted_at_ms := map_iso_to_ms(d.get("lastBootedAt"))) is not None
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def shutdown_simulators(started_at_ms: int, closed_at_ms: int) -> tuple[list[str], list[str]]:
    """(stopped, failed) lines for the simulators booted between the two times."""
    booted = list_booted_simulators()
    if booted is None:
        return [], ["simctl did not list the booted simulators, so none was shut down"]
    stopped: list[str] = []
    failed: list[str] = []
    for device in booted:
        if not started_at_ms <= device.booted_at_ms <= closed_at_ms:
            continue
        done = _run_simctl("shutdown", device.udid)
        if done is not None and done.returncode == 0:
            stopped.append(f"shut down simulator {device.name} ({device.udid})")
        else:
            failed.append(f"could not shut down simulator {device.name}: xcrun simctl shutdown {device.udid}")
    return stopped, failed


def _run_simctl(*args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["xcrun", "simctl", *args], capture_output=True, text=True, timeout=_SIMCTL_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
