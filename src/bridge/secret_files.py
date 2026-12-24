"""Rule R1j for the files in the config's secret_dirs, whose names need not say they hold secrets."""

import os
import re
import shlex

from bridge.command_rules import RULE_REFUSED, load_command_rules
from bridge.guard import SHELLS, is_path_under, list_commands_with_directory, list_input_files, read_short_cluster

_SECRET_DIR_HINT = (
    "{path} is in one of secret_dirs, which hold secrets or another Guild's files: "
    "ls, wc -c, grep -c or -l, and set -a; source pass."
)
_PRINTING_PROGRAMS = frozenset(
    {"cat", "less", "more", "head", "tail", "sed", "awk", "cut", "xxd", "od", "strings", "base64", "sqlite3"}
)
_SEARCH_PROGRAMS = {"grep": "clLq", "rg": "clq"}
"""Each search program's short flags that print no matched line; rg -L follows links instead."""
_SILENT_LONG_FLAGS = frozenset({
    "--count", "--count-matches", "--files-with-matches", "--files-without-match", "--quiet", "--silent",
})  # fmt: skip
_KEY_NAME_RE = re.compile(r"\^(?:(?:\[(?:A-Z|0-9|_)+\]|[A-Z0-9_])(?:\*|\+|\\\+)?)+=")
"""A grep pattern that matches a line's start up to its =, in capitals only: a base64 line of a key file in the same
directory is not one."""
_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SEARCH_VALUE_LETTERS = frozenset("efmABCgt")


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
        _find_secret_print_refusal(command, secret_dirs, cwd, home)
        if tool == "Bash" and isinstance(command, str)
        else None
    )


def _find_secret_print_refusal(
    command: str, secret_dirs: tuple[str, ...], cwd: str | None, home: str | None, depth: int = 0
) -> str | None:
    for words, directory, redirected in list_commands_with_directory(command, cwd, home):
        program, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        if program in SHELLS and "-c" in args[:-1] and depth < 2:
            if found := _find_secret_print_refusal(args[args.index("-c") + 1], secret_dirs, directory, home, depth + 1):
                return found
            continue
        if program in _SEARCH_PROGRAMS and prints_no_value(program, args):
            continue
        if program not in (*_PRINTING_PROGRAMS, *_SEARCH_PROGRAMS, "tee"):
            continue
        inputs = list_input_files(redirected)
        # tee prints its stdin; its arguments are files it writes.
        for word in inputs if program == "tee" else [*args, *inputs]:
            path = word.removeprefix("file:") if program == "sqlite3" else word
            if path and not path.startswith("-") and is_path_under(directory, path, secret_dirs, home):
                return _map_path_to_refusal(path)
    return None


def _map_path_to_refusal(path: str) -> str:
    says = next(rule.says for rule in load_command_rules() if rule.id == "R1j")
    return RULE_REFUSED.format(id="R1j", says=f"{says} {_SECRET_DIR_HINT.format(path=path)}")


def prints_no_value(program: str, args: list[str]) -> bool:
    """A search that prints no matched line (-c, -l, -q), or only the key names of a KEY=value file (-o '^[A-Z_]*=')."""
    return program in _SEARCH_PROGRAMS and (_prints_nothing(args, _SEARCH_PROGRAMS[program]) or _prints_key_names(args))


def reads_only_example_files(args: list[str]) -> bool:
    """Every .env or credentials file named is a committed sample of one, such as .env.example."""
    names = [os.path.basename(a) for a in args]
    secrets = [n for n in names if n.startswith(".env") or n.endswith(("credentials", "credentials.json"))]
    return bool(secrets) and all(n.endswith(_EXAMPLE_SUFFIXES) for n in secrets)


def _prints_key_names(args: list[str]) -> bool:
    """Only the flags listed pass: -v, -i, -r (rg's replace) and context lines would print more than the match."""
    letters: set[str] = set()
    patterns: list[str] = []
    positional: list[str] = []
    words = iter(args)
    for arg in words:
        if arg.startswith("--"):
            if arg not in ("--only-matching", "--no-filename", "--"):
                return False
            letters.add("o" if arg == "--only-matching" else "h")
        elif arg.startswith("-") and len(arg) > 1:
            flags, taken, value = arg[1:].partition("e")
            if set(flags) - set("oEhHns"):
                return False
            letters |= set(flags)
            if taken:
                patterns.append(value or next(words, ""))
        else:
            positional.append(arg)
    patterns = patterns or positional[:1]
    return "o" in letters and bool(patterns) and all(_KEY_NAME_RE.fullmatch(p) for p in patterns)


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
