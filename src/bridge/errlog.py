import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from bridge.config import state_dir


def log_error(context: str, detail: str) -> None:
    _append("errors.log", context, detail)


def log_slow(context: str, detail: str) -> None:
    """Work that was slow but got done: kept apart, so errors.log holds only what failed."""
    _append("slow.log", context, detail)


def _append(name: str, context: str, detail: str) -> None:
    try:
        directory = state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / name).open("a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {context}\n{detail}\n")
    except OSError:
        pass


_LINE_RE = re.compile(r"[^\n]*\n|[^\n]+")


class StampedLines:
    """A stream whose every line starts with its UTC time, flushed at each line end: serve's stdout and stderr, so
    serve.log dates every line, a traceback's included. print() writes the text and its newline apart, hence the
    state."""

    def __init__(self, stream: TextIO, clock: Callable[[], float] = time.time) -> None:
        self._stream, self._clock = stream, clock
        self._lock = threading.Lock()
        self._at_line_start = True

    def write(self, text: str) -> int:
        with self._lock:
            pieces: list[str] = []
            for line in _LINE_RE.findall(text):
                if self._at_line_start:
                    pieces.append(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime(self._clock())))
                pieces.append(line)
                self._at_line_start = line.endswith("\n")
            self._stream.write("".join(pieces))
            if "\n" in text:
                self._stream.flush()
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)


REPEAT_COUNT = 3
REPEAT_WITHIN_S = 600
_ENTRY_START_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) (.*)$", re.MULTILINE)
_ENTRY_START_BYTES_RE = re.compile(rb"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d ", re.MULTILINE)


@dataclass
class RepeatedError:
    error: str
    """The entry's last line, e.g. "sqlite3.OperationalError: database is locked"; the same text is the same error."""
    seen_at: list[float] = field(default_factory=list[float])
    contexts: list[str] = field(default_factory=list[str])
    """The contexts that logged it, e.g. "hook PostToolUse", "maintain_forever", first seen first."""
    told: bool = False


class RepeatedErrors:
    """Reads what errors.log gained since the last look, from its end at start. An error seen REPEAT_COUNT times
    within REPEAT_WITHIN_S is due to be told once; after that long without it, it is due again when it repeats."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = path.stat().st_size if path.exists() else 0
        self._size_seen: int | None = None
        self._errors: dict[str, RepeatedError] = {}

    def take(self, now_s: float) -> list[RepeatedError]:
        for at, context, error in self._read_new_entries():
            found = self._errors.setdefault(error, RepeatedError(error))
            found.seen_at = [seen for seen in found.seen_at if at - seen <= REPEAT_WITHIN_S]
            if not found.seen_at:
                found.told, found.contexts = False, []
            found.seen_at.append(at)
            if context not in found.contexts:
                found.contexts.append(context)
        due: list[RepeatedError] = []
        for error, found in list(self._errors.items()):
            found.seen_at = [at for at in found.seen_at if now_s - at <= REPEAT_WITHIN_S]
            if not found.seen_at:
                del self._errors[error]
            elif not found.told and len(found.seen_at) >= REPEAT_COUNT:
                due.append(found)
        return due

    def mark_told(self, error: str) -> None:
        if found := self._errors.get(error):
            found.told = True

    def _read_new_entries(self) -> list[tuple[float, str, str]]:
        try:
            size = self._path.stat().st_size
            if size < self._offset:
                self._offset = 0
            with self._path.open("rb") as f:
                f.seek(self._offset)
                data = f.read(size - self._offset)
        except FileNotFoundError:
            self._offset = 0
            return []
        if size != self._size_seen:
            # The last entry may still be being written: it is read at the first look that finds the log unchanged.
            self._size_seen = size
            starts = [m.start() for m in _ENTRY_START_BYTES_RE.finditer(data)]
            data = data[: starts[-1]] if starts else b""
        self._offset += len(data)
        return map_errors_log_to_entries(data.decode("utf-8", "replace"))


def map_errors_log_to_entries(text: str) -> list[tuple[float, str, str]]:
    """errors.log entries as (local time in epoch seconds, context, last line); its times are local, as _append writes
    them."""
    starts = list(_ENTRY_START_RE.finditer(text))
    entries: list[tuple[float, str, str]] = []
    for number, start in enumerate(starts):
        detail = text[start.end() : starts[number + 1].start() if number + 1 < len(starts) else len(text)]
        lines = [line.strip() for line in detail.splitlines() if line.strip()]
        context = start.group(2).strip()
        entries.append(
            (time.mktime(time.strptime(start.group(1), "%Y-%m-%dT%H:%M:%S")), context, (lines or [context])[-1][:300])
        )
    return entries
