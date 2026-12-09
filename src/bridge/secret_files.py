"""Rule R1j for the files in the config's secret_dirs, whose names need not say they hold secrets."""

import os
import re
from itertools import pairwise

from bridge.guard import is_inside, list_commands_by_directory, read_short_cluster

SECRET_READ_REFUSAL = (
    "bridge rule R1j: Never read secret values, even filtered. Key names only. {path} is in a secret directory: "
    "ls, wc -c, grep -c or -l, and set -a; source pass. (Refused. To change the rule, ask your lead.)"
)
_PRINTERS = frozenset({"cat", "less", "more", "head", "tail", "sed", "awk", "cut", "xxd", "od", "strings", "base64"})
_SEARCHERS = {"grep": "clLq", "rg": "clq"}
"""Each search program's short flags that print no matched line; rg -L follows links instead."""
_SILENT_LONG_FLAGS = frozenset({
    "--count", "--count-matches", "--files-with-matches", "--files-without-match", "--quiet", "--silent",
})  # fmt: skip
_SEARCH_VALUE_LETTERS = frozenset("efmABCgt")
_INPUT_RE = re.compile(r"\d*<(?![<>&])")


def find_secret_read_refusal(
    secret_dirs: tuple[str, ...], tool: str, tool_input: dict[str, object], cwd: str, home: str | None = None
) -> str | None:
    """A Read of a file in a secret directory, or a shell command that would print one: a printing program or grep
    reading it as an argument or on stdin. With home, the command runs on a worker host."""
    file_path = tool_input.get("file_path")
    if tool == "Read" and isinstance(file_path, str) and is_inside(None, file_path, secret_dirs):
        return SECRET_READ_REFUSAL.format(path=file_path)
    command = tool_input.get("command")
    if not secret_dirs or tool != "Bash" or not isinstance(command, str):
        return None
    for words, directory, redirected in list_commands_by_directory(command, cwd, home):
        program, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        inputs = [_INPUT_RE.sub("", r, count=1) for r in redirected if _INPUT_RE.match(r)]
        inputs += [after for sign, after in pairwise(redirected) if _INPUT_RE.fullmatch(sign)]
        if program in _SEARCHERS and _prints_nothing(args, _SEARCHERS[program]):
            continue
        if program not in (*_PRINTERS, *_SEARCHERS, "tee"):
            continue
        # tee prints its stdin; its arguments are files it writes.
        for word in inputs if program == "tee" else [*args, *inputs]:
            if word and not word.startswith("-") and is_inside(directory, word, secret_dirs, home):
                return SECRET_READ_REFUSAL.format(path=word)
    return None


def _prints_nothing(args: list[str], silent_letters: str) -> bool:
    for arg in args:
        if arg == "--":
            break
        if arg.split("=", 1)[0] in _SILENT_LONG_FLAGS:
            return True
        if arg.startswith("-") and not arg.startswith("--"):
            letter, _ = read_short_cluster(arg, _SEARCH_VALUE_LETTERS)
            if set(silent_letters) & set(arg[1 : arg.index(letter, 1)] if letter else arg[1:]):
                return True
    return False


def list_secret_dir_names(secret_dirs: tuple[str, ...]) -> list[str]:
    """The last name of each directory: a command that reaches inside one names it, or runs with its cwd there, which
    the hook's payload carries."""
    return [name for d in secret_dirs if (name := os.path.basename(os.path.normpath(d)))]
