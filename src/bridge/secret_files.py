"""Rule R1j for the files in the config's secret_dirs, whose names need not say they hold secrets."""

import os
import re
import shlex
from itertools import pairwise

from bridge.command_rules import RULE_REFUSED, load_command_rules
from bridge.guard import is_path_under, list_commands_by_directory, read_short_cluster

_SECRET_DIR_HINT = "{path} is in a secret directory: ls, wc -c, grep -c or -l, and set -a; source pass."
_PRINTERS = frozenset({"cat", "less", "more", "head", "tail", "sed", "awk", "cut", "xxd", "od", "strings", "base64"})
_SEARCHERS = {"grep": "clLq", "rg": "clq"}
"""Each search program's short flags that print no matched line; rg -L follows links instead."""
_SILENT_LONG_FLAGS = frozenset({
    "--count", "--count-matches", "--files-with-matches", "--files-without-match", "--quiet", "--silent",
})  # fmt: skip
_SEARCH_VALUE_LETTERS = frozenset("efmABCgt")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_INPUT_RE = re.compile(r"\d*<(?![<>&])")


def find_secret_read_refusal(
    secret_dirs: tuple[str, ...], tool: str, tool_input: dict[str, object], cwd: str, home: str | None = None
) -> str | None:
    """A Read of a file in a secret directory, a Grep printing lines from one, or a shell command that would print one:
    a printing program or grep reading it as an argument or on stdin, also inside sh -c. With home, the command runs
    on a worker host."""
    if not secret_dirs:
        return None
    path = tool_input.get("file_path") if tool == "Read" else None
    if tool == "Grep" and tool_input.get("output_mode") == "content":
        path = tool_input.get("path") or cwd
    if isinstance(path, str) and is_path_under(None, path, secret_dirs):
        return _map_path_to_refusal(path)
    command = tool_input.get("command")
    return (
        _find_printed_secret(command, secret_dirs, cwd, home) if tool == "Bash" and isinstance(command, str) else None
    )


def _find_printed_secret(
    command: str, secret_dirs: tuple[str, ...], cwd: str | None, home: str | None, depth: int = 0
) -> str | None:
    for words, directory, redirected in list_commands_by_directory(command, cwd, home):
        program, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        if program in _SHELLS and "-c" in args[:-1] and depth < 2:
            if found := _find_printed_secret(args[args.index("-c") + 1], secret_dirs, directory, home, depth + 1):
                return found
            continue
        if program in _SEARCHERS and _prints_nothing(args, _SEARCHERS[program]):
            continue
        if program not in (*_PRINTERS, *_SEARCHERS, "tee"):
            continue
        inputs = [_INPUT_RE.sub("", r, count=1) for r in redirected if _INPUT_RE.match(r)]
        inputs += [after for sign, after in pairwise(redirected) if _INPUT_RE.fullmatch(sign)]
        # tee prints its stdin; its arguments are files it writes.
        for word in inputs if program == "tee" else [*args, *inputs]:
            if word and not word.startswith("-") and is_path_under(directory, word, secret_dirs, home):
                return _map_path_to_refusal(word)
    return None


def _map_path_to_refusal(path: str) -> str:
    says = next(rule.says for rule in load_command_rules() if rule.id == "R1j")
    return RULE_REFUSED.format(id="R1j", says=f"{says} {_SECRET_DIR_HINT.format(path=path)}")


def _prints_nothing(args: list[str], silent_letters: str) -> bool:
    words = iter(args)
    for arg in words:
        if arg == "--":
            break
        if not arg.startswith("-"):
            continue
        if arg.split("=", 1)[0] in _SILENT_LONG_FLAGS:
            return True
        if arg.startswith("--"):
            continue
        letter, value = read_short_cluster(arg, _SEARCH_VALUE_LETTERS)
        if set(silent_letters) & set(arg[1 : arg.index(letter, 1)] if letter else arg[1:]):
            return True
        if letter and value is None:
            next(words, None)  # the option's value, such as a pattern after -e
    return False


def list_secret_dir_globs(secret_dirs: tuple[str, ...], quote: bool = False) -> list[str]:
    """A glob on the last name of each directory: a command that reaches inside one names it, or runs with its cwd
    there, which the hook's payload carries. Quoted for a shell's case; unquoted for fnmatch."""
    names = [name for d in secret_dirs if (name := os.path.basename(os.path.normpath(d)))]
    return [f"*{shlex.quote(name) if quote else name}*" for name in names]
