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


@dataclass
class RepeatedError:
    context: str
    error: str
    """The entry's last line, e.g. "sqlite3.OperationalError: database is locked"."""
    seen_at: list[float] = field(default_factory=list[float])
    """The times of its last REPEAT_COUNT entries, as the entries are stamped."""
    repeated: bool = False
    told: bool = False


class RepeatedErrors:
    """Reads the whole lines errors.log gained since the last look, from its end at start. One context's error seen
    REPEAT_COUNT times within REPEAT_WITHIN_S, by the entries' own times, is due until told; after that long without
    it, it can be due again."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = path.stat().st_size if path.exists() else 0
        self._errors: dict[tuple[str, str], RepeatedError] = {}

    def take(self, now_s: float) -> list[RepeatedError]:
        for at, context, error in self._read_new_entries():
            found = self._errors.setdefault((context, error), RepeatedError(context, error))
            if found.seen_at and at - found.seen_at[-1] > REPEAT_WITHIN_S:
                found.seen_at, found.repeated, found.told = [], False, False
            found.seen_at = [*found.seen_at, at][-REPEAT_COUNT:]
            if len(found.seen_at) == REPEAT_COUNT and at - found.seen_at[0] <= REPEAT_WITHIN_S:
                found.repeated = True
        for key, found in list(self._errors.items()):
            # A repeat not yet told stays until it is: a failed send is tried again at the next look.
            if now_s - found.seen_at[-1] > REPEAT_WITHIN_S and (found.told or not found.repeated):
                del self._errors[key]
        return [found for found in self._errors.values() if found.repeated and not found.told]

    def _read_new_entries(self) -> list[tuple[float, str, str]]:
        try:
            with self._path.open("rb") as f:
                size = f.seek(0, 2)
                if size < self._offset:
                    self._offset = 0
                f.seek(self._offset)
                data = f.read(size - self._offset)
        except FileNotFoundError:
            self._offset = 0
            return []
        data = data[: data.rfind(b"\n") + 1]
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
