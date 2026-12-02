"""The short rule list of command_rules.toml, which the shell guard checks after its own rules, and the log of the
confirms agents give for its rules."""

import fcntl
import json
import re
import time
import tomllib
from dataclasses import dataclass
from functools import cache
from itertools import pairwise
from pathlib import Path
from typing import cast

from bridge.config import state_dir
from bridge.guard import segment_command

RULES_PATH = Path(__file__).with_name("command_rules.toml")
CONFIRMS_LOG = "command-confirms.jsonl"
CONFIRM_ENV = "BRIDGE_CONFIRM"
MIN_REASON_WORDS = 6
TOOL_CONFIRM_MS = 10 * 60_000
"""How long a confirm given for a tool rule covers that session's next call of the tool."""
_ACTIONS = ("refuse", "confirm")
_PATTERN_RE = re.compile(r"[A-Za-z0-9 _./-]+")
_PREFILTER_RE = re.compile(r"[A-Za-z0-9 *_./-]+")


@dataclass(frozen=True)
class CommandRule:
    id: str
    action: str
    says: str
    match: tuple[str, ...] = ()
    context: str = ""
    tool: str = ""
    field: str = ""
    unless: tuple[str, ...] = ()
    prefilter: tuple[str, ...] = ()
    ask: str = ""
    yes_examples: tuple[str, ...] = ()
    no_examples: tuple[str, ...] = ()


@cache
def load_command_rules(path: Path = RULES_PATH) -> tuple[CommandRule, ...]:
    raw = tomllib.loads(path.read_text(encoding="utf-8")).get("rule", [])
    rules = tuple(_map_table_to_rule(cast(dict[str, object], table)) for table in cast(list[object], raw))
    ids = [rule.id for rule in rules]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path.name}: rule ids repeat")
    return rules


def _map_table_to_rule(table: dict[str, object]) -> CommandRule:
    def text(key: str) -> str:
        value = table.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"rule {table.get('id')!r}: {key} must be a string")
        return value.strip()

    def texts(key: str) -> tuple[str, ...]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in cast(list[object], value)):
            raise ValueError(f"rule {table.get('id')!r}: {key} must be a list of strings")
        return tuple(cast(list[str], value))

    rule = CommandRule(
        id=text("id"), action=text("action"), says=text("says"), match=texts("match"), context=text("context"),
        tool=text("tool"), field=text("field"), unless=texts("unless"), prefilter=texts("prefilter"), ask=text("ask"),
        yes_examples=texts("yes_examples"), no_examples=texts("no_examples"),
    )  # fmt: skip
    if unknown := set(table) - set(CommandRule.__dataclass_fields__):
        raise ValueError(f"rule {rule.id!r}: unknown keys {sorted(unknown)}")
    kinds = [bool(rule.match), bool(rule.tool and rule.field), bool(rule.prefilter and rule.ask)]
    if not rule.id or not rule.says or rule.action not in _ACTIONS or kinds.count(True) != 1:
        raise ValueError(
            f"rule {rule.id!r}: needs an id, says, action refuse or confirm, and one of match, tool with field, or "
            "prefilter with ask"
        )
    if rule.context not in ("", "prod"):
        raise ValueError(f"rule {rule.id!r}: context may only be prod")
    if bad := [g for g in rule.match if not _PATTERN_RE.fullmatch(g)]:
        raise ValueError(f"rule {rule.id!r}: patterns may only use letters, digits, spaces and _ . / -: {bad}")
    if bad := [g for g in rule.prefilter if not _PREFILTER_RE.fullmatch(g)]:
        raise ValueError(f"rule {rule.id!r}: prefilter globs may only use letters, digits, spaces and * _ . / -: {bad}")
    return rule


def list_command_rule_globs() -> list[str]:
    """The shell gate's patterns for the rules' patterns, on the whole hook payload, letters in either case, and one for
    a confirm, which a tool rule takes from a command of its own."""
    patterns = [p for rule in load_command_rules() for p in (*rule.match, *rule.prefilter)]
    either_case = ("".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in p) for p in patterns)
    gate_globs = (re.sub(r"\*+", "*", "*" + "*".join(p.split()) + "*") for p in either_case)
    return [*dict.fromkeys(gate_globs), f"*{CONFIRM_ENV}=*"]


# Programs whose first positional words are subcommands (aws ecs update-service), sent as they are.
_SUBCOMMAND_PROGRAMS = frozenset({"aws", "kubectl", "helm", "git", "gh", "docker", "gcloud", "az", "terraform"})
_SUBCOMMAND_RE = re.compile(r"[a-z][a-z0-9-]*")
_FLAG_RE = re.compile(r"--[a-z][a-z0-9-]*|-[A-Za-z]{1,3}")
_PATH_RE = re.compile(r"(?:\.{0,2}/|~/|\.(?=[A-Za-z]))[\w./~-]*|\$\{?[A-Za-z_]\w*\}?")
_LONG_RUN_RE = re.compile(r"[A-Za-z0-9]{16,}")
_REDIRECTION_RE = re.compile(r"(\d*(?:<<-?|<<<|>>|>\||<>|[<>]&?|&>>?))(.*)")
_SHELL_PROGRAMS = frozenset({"sh", "bash", "zsh", "dash"})
SENT_MASK = "[value]"


def map_command_to_sent_text(command: str) -> str | None:
    """The command as it may leave this machine: its skeleton from the guard's lexer, never the raw text. Only the
    program, subcommand words, flag names, operators, redirection signs, path-shaped words (./x, /x, ~/x, .env) and
    $NAME references are sent; every other word becomes [value], or [prod value] when it names prod. None, so nothing
    is sent, when the lexer reads no command or a heredoc feeds a shell, whose script would be hidden."""
    redirections: list[list[str]] = []
    segments = segment_command(command, redirections=redirections)
    if not any(words for words, _ in segments):
        return None
    parts: list[str] = []
    for (words, joined_by), after in zip(segments, redirections, strict=True):
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1]
        if program in _SHELL_PROGRAMS and any(w.startswith("<<") for w in words):
            return None
        sent = [program if _SUBCOMMAND_RE.fullmatch(program) else _map_value(words[0])]
        # Subcommand words run until the first other positional word; a word after a flag may be its value.
        subcommands = program in _SUBCOMMAND_PROGRAMS
        for previous, word in pairwise(words):
            positional = not word.startswith("-") and not (previous.startswith("-") and "=" not in previous)
            subcommands = subcommands and (not positional or bool(_SUBCOMMAND_RE.fullmatch(word)))
            sent.append(word if subcommands and positional else _map_argument(word))
        for word in after:
            sign, target = cast(re.Match[str], _REDIRECTION_RE.match(word) or re.match(r"()(.*)", word)).groups()
            sent += [w for w in (sign, target and _map_value(target)) if w]
        parts += [joined_by.strip() or ";", " ".join(sent)] if parts else [" ".join(sent)]
    return " ".join(parts)


def _map_argument(word: str) -> str:
    if not word.startswith("-") or word == "-":
        return _map_value(word)
    name, equals, value = word.partition("=")
    sent_name = name if _FLAG_RE.fullmatch(name) else "-[value]"
    return f"{sent_name}={_map_value(value)}" if equals else sent_name


def _map_value(word: str) -> str:
    if _PATH_RE.fullmatch(word) and not _LONG_RUN_RE.search(word):
        return word
    return "[prod value]" if "prod" in word.casefold() else SENT_MASK


def read_confirms(session: str) -> list[dict[str, object]]:
    try:
        lines = (state_dir() / CONFIRMS_LOG).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    found: list[dict[str, object]] = []
    for line in lines:
        try:
            entry = cast(object, json.loads(line))
        except ValueError:  # a line cut by a full disk or a crash: the rest still counts
            continue
        if isinstance(entry, dict) and cast(dict[str, object], entry).get("session") == session:
            found.append(cast(dict[str, object], entry))
    return found


def append_confirm(entry: dict[str, object]) -> None:
    path = state_dir() / CONFIRMS_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"at": time.time_ns() // 1_000_000, **entry}) + "\n")


def take_tool_confirm(session: str, rule_id: str, tool: str) -> bool:
    """Whether the session's last line for this rule is a confirm under TOOL_CONFIRM_MS old, and if so spends it; under
    a lock, as parallel tool calls of one session would each find it unspent."""
    path = state_dir() / CONFIRMS_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        entries = [e for e in read_confirms(session) if e.get("id") == rule_id]
        last = entries[-1] if entries else {}
        at = last.get("at")
        now = time.time_ns() // 1_000_000
        if "reason" not in last or not isinstance(at, int) or now - at > TOOL_CONFIRM_MS:
            return False
        log.write(json.dumps({"at": now, "session": session, "id": rule_id, "used_by": tool}) + "\n")
        return True
