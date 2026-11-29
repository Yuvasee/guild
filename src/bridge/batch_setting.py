import os
import re
import tomllib
from pathlib import Path

from bridge.config import Config
from bridge.errors import UsageError

_TABLE_HEADER = re.compile(r"^\s*\[\[?[\w.\-\"' ]+\]\]?\s*(#.*)?$")


def describe_batching(config: Config) -> str:
    if not config.batch_age_min:
        return f"batching off: each message wakes its tab at once (when on: {_when_on(config)})"
    return f"batching on: {_when_on(config)}"


def _when_on(config: Config) -> str:
    minutes = config.batch_age_min or config.batch_on_age_min or Config().batch_age_min
    return f"{config.batch_count} messages or {minutes:g} min"


def map_command_to_values(
    config: Config, action: str, minutes: float | None, messages: int | None
) -> dict[str, int | float]:
    """The keys `guild batch <action>` writes; `off` keeps the minutes it turns off in batch_on_age_min."""
    if action == "off":
        return {"batch_age_min": 0, "batch_on_age_min": config.batch_age_min or config.batch_on_age_min}
    if action == "on":
        back = config.batch_age_min or config.batch_on_age_min or Config().batch_age_min
        return {"batch_age_min": back, "batch_on_age_min": back}
    if minutes is None and messages is None:
        raise UsageError("guild batch set needs --minutes, --messages or both")
    values: dict[str, int | float] = {}
    if minutes is not None:
        if minutes < 0:
            raise UsageError("--minutes is at least 0 (0 is off)")
        values["batch_age_min"] = minutes
        values["batch_on_age_min"] = minutes or config.batch_age_min or config.batch_on_age_min
    if messages is not None:
        if messages < 1:
            raise UsageError("--messages is at least 1")
        values["batch_count"] = messages
    return values


def write_top_level_keys(path: Path, values: dict[str, int | float]) -> None:
    """Sets top-level keys in a TOML file, the rest byte for byte; refuses a result that changes anything else."""
    old = path.read_text() if path.exists() else ""
    lines = old.splitlines(keepends=True)
    end = next((i for i, line in enumerate(lines) if _TABLE_HEADER.match(line)), len(lines))
    for key, value in values.items():
        text = f"{key} = {value!r}\n"
        key_line = re.compile(rf"^\s*{key}\s*=")
        at = next((i for i in range(end) if key_line.match(lines[i])), None)
        if at is not None:
            lines[at] = text
            continue
        at = end
        while at > 0 and not lines[at - 1].strip():
            at -= 1
        if at and not lines[at - 1].endswith("\n"):
            lines[at - 1] += "\n"
        lines.insert(at, text)
        end += 1
    new = "".join(lines)
    if {**tomllib.loads(old), **values} != tomllib.loads(new):
        raise UsageError(f"{path} was not changed: the edit would have altered more than {', '.join(values)}")
    temp = path.with_name(f".{path.name}.batch.tmp")
    temp.write_text(new)
    os.replace(temp, path)
