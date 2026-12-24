import json
import re
import shlex
import shutil
import socket
import tomllib
from pathlib import Path
from typing import Any, cast

from bridge import review_doc_check
from bridge.config import (
    PEOPLE_FILE,
    Config,
    claude_config_dir,
    config_path,
    guild_home,
    map_path_to_shown,
    map_toml_to_config,
    merge_people_file,
    state_dir,
    usage_log_path,
)
from bridge.errors import UsageError

_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,20}")
FIRST_PORT = 8770
_AGTERM_STATUS_MARK = "/agent-status/"
"""In the path of the hook script agterm's own installer writes; it sets a tab's busy and blocked marks."""


def create_guild(name: str, config: Config) -> tuple[Path, list[str]]:
    """Makes ~/.guild-<name> whole and links its launcher; returns the home and what the owner should know."""
    if not _NAME_RE.fullmatch(name):
        raise UsageError("a Guild's name is a lowercase letter, then up to 20 letters, digits or dashes")
    if guild_home() is not None:
        raise UsageError("GUILD_HOME is set: run this from the first Guild")
    home = Path.home() / f".guild-{name}"
    link = Path.home() / ".local/bin" / f"claude-{name}"
    for path in (home, link):
        if path.exists() or path.is_symlink():
            raise UsageError(f"{path} already exists")
    home.mkdir(mode=0o700)
    try:
        notes = _write_home(home, name, config)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(home / "bin" / link.name)
    except BaseException:
        shutil.rmtree(home)
        raise
    return home, notes


def _write_home(home: Path, name: str, config: Config) -> list[str]:
    for folder in ("bin", "claude/skills", "overlay", "pages", "people", "secrets", "state"):
        (home / folder).mkdir(parents=True, mode=0o700)
    settings = {
        "guild_workspace": f"\U0001f441 {name.upper()}",
        "dashboard_port": find_free_port(config.dashboard_port),
        "assistant_handle": config.assistant_handle,
        "agtermctl": config.agtermctl,
        "pages_dir": str(home / "pages"),
        "overlay_dir": str(home / "overlay"),
        "people_dir": str(home / "people"),
        "secret_dirs": list(dict.fromkeys([str(home / "secrets"), *list_guild_places(), *config.secret_dirs])),
    }
    (home / "config.toml").write_text(_convert_to_toml(settings), encoding="utf-8")
    # The config refuses people's names beside people_dir.
    (home / "people" / PEOPLE_FILE).write_text(_convert_to_toml({"owner_name": config.owner_name}), encoding="utf-8")
    map_toml_to_config(merge_people_file(tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))))

    notes: list[str] = []
    hooks = read_agterm_status_hooks(claude_config_dir() / "settings.json")
    if not hooks:
        notes.append("no agterm status hooks to copy: install them from agterm's Help menu, or busy tabs show idle")
    (home / "claude/settings.json").write_text(json.dumps({"hooks": hooks}, indent=2, ensure_ascii=False) + "\n")
    skill = claude_config_dir() / "skills/bridge"
    if skill.is_dir():
        copy_skill(skill, home)
    else:
        notes.append(f"no bridge skill in {skill}: copy agent/skills/bridge into {home / 'claude/skills'}")

    launcher = home / "bin" / f"claude-{name}"
    launcher.write_text(
        "#!/bin/sh\n"
        f"export GUILD_HOME={shlex.quote(str(home))}\n"
        'export CLAUDE_CONFIG_DIR="$GUILD_HOME/claude" PATH="$GUILD_HOME/bin:$PATH"\n'
        'exec claude "$@"\n'
    )
    launcher.chmod(0o755)
    return notes


def list_guild_places() -> list[str]:
    """Where this Guild keeps its files, which another Guild's agents must not read."""
    places = (usage_log_path().parent, state_dir(), claude_config_dir(), config_path())
    return [str(place) for place in places]


def _convert_to_toml(values: dict[str, Any]) -> str:
    # TOML reads JSON's strings, numbers and lists of strings, but not its \ud83d-style escapes.
    return "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in values.items())


def copy_skill(source: Path, home: Path) -> None:
    """Over the copy there, if any, whose house.md stays: deploy.sh runs it too, so the skill follows the code."""
    target = home / "claude/skills/bridge"
    shutil.copytree(source, target, ignore=_list_first_guilds_own_files, dirs_exist_ok=True)
    # In a checkout this one is a link out of the folder, so it was left out.
    shutil.copyfile(review_doc_check.__file__, target / "review_doc_check.py")
    # The texts name the first Guild's folder, which this Guild's agents may not read.
    for path in target.glob("*.md"):
        if path.name != "house.md":
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace("~/.claude/skills/bridge", map_path_to_shown(target)), encoding="utf-8")


def _list_first_guilds_own_files(folder: str, names: list[str]) -> set[str]:
    """house.md holds the first Guild's own rules, and a link out of the folder may lead to any private file."""
    root = Path(folder).resolve()
    linked_outside = {name for name in names if not (root / name).resolve().is_relative_to(root)}
    return linked_outside | {name for name in names if name == "house.md" or name.startswith(".")}


def find_free_port(first_guilds_port: int) -> int:
    # A Guild whose service is stopped holds no socket, only its config's number.
    taken = {first_guilds_port} | {_read_port(config) for config in Path.home().glob(".guild-*/config.toml")}
    for port in range(FIRST_PORT, FIRST_PORT + 100):
        if port in taken:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise UsageError(f"no free port from {FIRST_PORT} to {FIRST_PORT + 99}")


def _read_port(config: Path) -> object:
    try:
        return tomllib.loads(config.read_text(encoding="utf-8")).get("dashboard_port")
    except (OSError, ValueError):
        return None


def read_agterm_status_hooks(settings_path: Path) -> dict[str, list[dict[str, Any]]]:
    try:
        settings: Any = json.loads(settings_path.read_text(encoding="utf-8"))
        events = cast(dict[str, list[dict[str, Any]]], settings.get("hooks", {}))
        kept: dict[str, list[dict[str, Any]]] = {}
        for event, groups in events.items():
            for group in groups:
                if entries := [e for e in group["hooks"] if _AGTERM_STATUS_MARK in str(e.get("command"))]:
                    kept.setdefault(event, []).append({**group, "hooks": entries})
        return kept
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return {}
