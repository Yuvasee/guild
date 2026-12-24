import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from itertools import pairwise
from pathlib import PurePosixPath
from typing import cast
from urllib.parse import unquote

from bridge.agent_prefix import (
    CLAUDE_PREFIX,
    LINEAR_CREATE_ISSUE_TOOL,
    LINEAR_ISSUE_TOOLS,
    LINEAR_SAVE_ISSUE_TOOL,
    LINEAR_WRITE_TOOLS,
    TITLE_RULE,
    is_prefixed,
    strip_agent_prefix,
)
from bridge.backport import is_backport_base
from bridge.colleague_comments import SUBSTANTIVE, list_unhandled_colleague_comments
from bridge.config import Config
from bridge.domains import find_issue_keys
from bridge.gitinfo import RepoFacts, read_git_info, read_repo_facts
from bridge.guard import SHELL_KEYWORDS, SHELLS, HostRepoReader, RepoReader, segment_command
from bridge.refs import names_issue, needs_issue
from bridge.restricted import (
    find_closed_area_block,
    find_restricted_block,
    find_session_surface,
    list_touched,
    map_row_to_files,
)
from bridge.review_doc_check import find_unsourced_owner_words, map_owner_words_to_refusal

_HEREDOC_SUBSTITUTION_RE = re.compile(r"^\$\(\s*cat\s+<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n\s*\2\s*\)$", re.DOTALL)
_GIT_GLOBAL_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_GH_GLOBAL_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname"})
_PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_GH_FILL = frozenset({"--fill", "-f", "--fill-first", "--fill-verbose"})
_BODY_FILE_MAX_BYTES = 1_000_000
_GIT_DIFF_BUDGET_S = 2.5


@dataclass(frozen=True)
class _Options:
    """The value-taking options of one command, by long name and short letter, each mapped to one key."""

    longs: dict[str, str]
    shorts: dict[str, str]
    git: bool = False
    """git takes an unambiguous prefix of a long name, and keeps the '=' of -m=x in the value; pflag does neither."""


def _options(spec: str, git: bool = False) -> _Options:
    """From space-separated parts such as 'title/t': the key and long name first, then any short letter."""
    longs: dict[str, str] = {}
    shorts: dict[str, str] = {}
    for part in spec.split():
        names = part.split("/")
        for name in names:
            if len(name) == 1:
                shorts[name] = names[0]
            else:
                longs[name] = names[0]
    return _Options(longs, shorts, git)


_GH_GLOBAL = "repo/R hostname"
_GH_ISSUE_PR = _options(
    f"{_GH_GLOBAL} title/t body/b body-file/F base/B head/H assignee/a label/l milestone/m project/p reviewer/r "
    "template/T recover add-assignee remove-assignee add-label remove-label add-project remove-project add-reviewer "
    "remove-reviewer"
)
_GH_PR_ANSWER = _options(f"{_GH_GLOBAL} body/b body-file/F")
_GH_MERGE = _options(f"{_GH_GLOBAL} subject/t body/b body-file/F author-email/A match-head-commit")
_GH_API = _options(f"{_GH_GLOBAL} method/X header/H field/F raw-field/f input jq/q template/t preview/p cache")
_GIT_COMMIT = _options(
    "message/m file/F reuse-message/C reedit-message/c template/t author date fixup squash trailer cleanup "
    "pathspec-from-file",
    git=True,
)
_GIT_MERGE = _options("message/m file/F strategy/s strategy-option/X into-name cleanup", git=True)
_GH_LABEL = _options(f"{_GH_GLOBAL} name/n color/c description/d")
_API_LABELS_RE = re.compile(
    r"(?:^|/)repos/[^/\s]+/[^/\s]+/(?:(issues/[^/\s?]+)(/labels)?|labels)(?:/([^?\s]*))?/?(?:\?|$)"
)
_API_ANSWER_RE = re.compile(
    r"(?:https://api\.github\.com)?/?repos/([\w.-]+/[\w.-]+)/(pulls|issues)/(\d+)/(comments|reviews)(?:/(\d+)/replies)?/?(?:\?.*)?"
)
_GH_TITLE_COMMANDS = {
    (group, action): _GH_ISSUE_PR for group in ("pr", "issue") for action in ("create", "new", "edit")
}


def find_prefixed_titles(command: str) -> list[str]:
    """Titles a shell command would give a PR, an issue or a commit that start with the robot."""
    found: list[str] = []
    for tokens, _ in segment_command(command):
        found.extend(t for t in _map_tokens_to_titles(tokens) if is_prefixed(t))
    return found


def find_owner_label_writes(command: str, label: str) -> list[str]:
    """gh commands that would put the owner's label on a PR or issue, take it off, or edit or delete the label itself,
    also inside a loop, an if or a shell's -c script. Only commands that name it: one that clears every label is undone
    by the next poll."""
    wanted = label.strip().casefold()
    if not wanted:
        return []
    found: list[str] = []
    bodies: list[tuple[int, str]] = []
    for index, (tokens, _) in enumerate(segment_command(command, bodies)):
        while tokens and tokens[0] in SHELL_KEYWORDS:
            tokens = tokens[1:]
        if not tokens:
            continue
        program = PurePosixPath(tokens[0]).name
        if program in SHELLS:
            stdin = [text for owner, text in bodies if owner == index]
            scripts = [script for flag, script in pairwise(tokens[1:]) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag)]
            found += [w for script in [*scripts, *stdin] for w in find_owner_label_writes(script, label)]
        elif program == "eval":
            found += find_owner_label_writes(" ".join(tokens[1:]), label)
        elif program == "gh" and _writes_label(tokens[1:], wanted, command.casefold()):
            found.append(" ".join(tokens))
    return found


def map_label_write_to_denial(label: str, owner: str, command: str) -> str:
    return (
        f"bridge: only {owner}'s Publish sets the label {label}: it tells the review bot {owner} reviewed the PR. "
        f"This command would change it ({command[:120]}). Leave that label alone."
    )


def _writes_label(args: list[str], wanted: str, text: str) -> bool:
    """text: the whole command, casefolded, for a value the shell or a request body fills in."""
    group, i = _read_positional(args, 0)
    if group == "api":
        found, positional = _scan(args[i:], _GH_API)
        methods = [value.upper() for key, value in found if key == "method"]
        fields = [value.partition("=") for key, value in found if key in ("field", "raw-field")]

        def field(*names: str) -> list[str]:
            return [value for name, _, value in fields if name in names]

        has_input = any(key == "input" for key, _ in found)
        method = methods[-1] if methods else ("POST" if fields or has_input else "GET")
        match = _API_LABELS_RE.search(positional[0]) if positional else None
        if match is None or method in ("GET", "HEAD"):
            return False
        issue, on_labels, name = match.groups()
        if issue and not on_labels:
            named = field("labels", "labels[]")
        elif issue:
            named = [unquote(name or ""), *field("labels", "labels[]")]
        elif name:
            named = [unquote(name), *field("new_name")]
        else:
            # A repo's labels endpoint with no name creates a label, which puts it on nothing.
            return False
        return _names_label(named, wanted, text) or (has_input and wanted in text)
    action, i = _read_positional(args, i)
    if group in ("pr", "issue") and action in ("create", "new", "edit"):
        found, _ = _scan(args[i:], _GH_ISSUE_PR)
        return _names_label([v for k, v in found if k in ("label", "add-label", "remove-label")], wanted, text)
    if group == "label" and action in ("edit", "delete", "create"):
        found, positional = _scan(args[i:], _GH_LABEL)
        # create changes the label only with --force, which updates one that exists.
        if action == "create" and not any(a in ("-f", "--force") for a in args[i:]):
            return False
        return _names_label([*positional[:1], *(v for k, v in found if k == "name")], wanted, text)
    return False


def _names_label(values: list[str], wanted: str, text: str) -> bool:
    """gh and the labels endpoint take several labels joined by commas; GitHub matches names ignoring case. A value the
    shell fills in counts when the command spells the label anywhere, as in LABEL=…; gh … "$LABEL"."""
    parts = [part.strip().casefold() for value in values for part in _unwrap(value).split(",")]
    return wanted in parts or (any("$" in part for part in parts) and wanted in text)


PR_BODY_RULE = (
    f"bridge: a PR description no longer starts with '{CLAUDE_PREFIX}'; comments and issue descriptions still do. "
    "Drop it from the start of the body."
)
_GH_PR_BODY_COMMANDS = frozenset(("pr", action) for action in ("create", "new", "edit"))


def find_prefixed_pr_body(command: str, cwd: str | None, read_files: bool = True) -> bool:
    """A gh pr create or edit whose body starts with the robot. read_files is False where the command runs on another
    machine: a body file there is not read here."""
    for call in _list_gh_calls(command, cwd):
        found, positional = _scan(call.args, _GH_ISSUE_PR)
        if tuple(positional[:2]) not in _GH_PR_BODY_COMMANDS:
            continue
        values: dict[str, list[str]] = {}
        for key, value in found:
            values.setdefault(key, []).append(value)
        # Judged even when a $ makes the body unknown: the shell cannot change a literal start.
        if is_prefixed(_read_body(values, call.directory, command if read_files else "").text):
            return True
    return False


def find_prefixed_linear_title(tool: str, tool_input: dict[str, object]) -> str | None:
    if tool not in LINEAR_ISSUE_TOOLS:
        return None
    return next((t for t in _list_linear_texts(tool_input.get("title"), ("set", "prepend")) if is_prefixed(t)), None)


def _list_linear_texts(value: object, operations: tuple[str, ...]) -> list[str]:
    """The new text of a Linear title or description: a string, or the CreateIssue family's list of operations."""
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        return []
    texts: list[str] = []
    for item in cast(list[object], value):
        operation = cast(dict[str, object], item) if isinstance(item, dict) else {}
        kind, text = operation.get("type"), operation.get("value")
        if kind not in operations or not isinstance(text, str):
            continue
        if kind == "patch":
            text = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+"))
        texts.append(text)
    return texts


def is_linear_create(tool: str, tool_input: dict[str, object]) -> bool:
    """CreateIssue always creates; save_issue creates without an id; the update tools never do."""
    return tool == LINEAR_CREATE_ISSUE_TOOL or (tool == LINEAR_SAVE_ISSUE_TOOL and not tool_input.get("id"))


_BASIS_RE = re.compile(r"\bQ#\d+")
CREATE_RULE = "bridge: no new Linear issue without the owner's OK. Cite the Q#N of their card in the description."


def find_unbased_linear_create(tool: str, tool_input: dict[str, object]) -> bool:
    """The format of Q#N is checked, not that the card exists."""
    description = tool_input.get("description")
    return is_linear_create(tool, tool_input) and not (isinstance(description, str) and _BASIS_RE.search(description))


STATUS_AND_BASIS_RULE = (
    'bridge: a new Linear issue needs a status and its basis. Give state Todo (type "unstarted") when the owner said '
    'to do it, otherwise Backlog (type "backlog"), never Triage; and a "Basis: Q#N" line in the description.'
)


def find_unstated_linear_create(tool: str, tool_input: dict[str, object]) -> bool:
    """A create with no status or with Triage. A status given only as an id passes: its name is not known here."""
    if not is_linear_create(tool, tool_input):
        return False
    state = tool_input.get("state")
    if isinstance(state, dict):
        given = cast(dict[str, object], state)
        state = given.get("type") or given.get("name") or given.get("id")
    return not (isinstance(state, str) and state.strip()) or state.strip().casefold() == "triage"


PROJECT_RULE = (
    "bridge: a new Linear issue needs a project, or it shows on no project's page. Pick one the team already uses "
    "(list_projects with the team) and pass it as project."
)


def find_projectless_linear_create(tool: str, tool_input: dict[str, object]) -> bool:
    project = tool_input.get("project")
    if isinstance(project, dict):
        project = cast(dict[str, object], project).get("id")
    return is_linear_create(tool, tool_input) and not (isinstance(project, str) and project.strip())


def map_titles_to_denial(titles: list[str]) -> str:
    shown = titles[0].strip().splitlines()[0][:120]
    return (
        f"bridge: {TITLE_RULE}. This would title something '{shown}'. Retitle it without the prefix "
        f"('{strip_agent_prefix(shown)[:120]}')."
    )


def _map_tokens_to_titles(tokens: list[str]) -> list[str]:
    if not tokens:
        return []
    if tokens[0] == "git":
        return _git_titles(tokens[1:])
    if tokens[0] == "gh":
        return _gh_titles(tokens[1:])
    return []


def _git_titles(args: list[str]) -> list[str]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_GLOBAL_VALUE_OPTIONS else 1
    if i >= len(args) or args[i] not in ("commit", "merge"):
        return []
    found, _ = _scan(args[i + 1 :], _GIT_COMMIT if args[i] == "commit" else _GIT_MERGE)
    keys = [key for key, _ in found]
    # A fixup or squash commit takes its subject from the commit it names; -m only adds to the body.
    if "fixup" in keys or "squash" in keys:
        return []
    return [_first_line(value) for key, value in found if key == "message"][:1]


def _gh_titles(args: list[str]) -> list[str]:
    group, i = _read_positional(args, 0)
    if group == "api":
        found, positional = _scan(args[i:], _GH_API)
        methods = [value.upper() for key, value in found if key == "method"]
        # graphql fields are query variables, and a GET sends fields as query parameters: neither names a title.
        if positional[:1] == ["graphql"] or methods[-1:] == ["GET"]:
            return []
        fields = (value.partition("=") for key, value in found if key in ("field", "raw-field"))
        return [_unwrap(value) for name, eq, value in fields if name == "title" and eq]
    action, i = _read_positional(args, i)
    if (group, action) == ("pr", "merge"):
        found, _ = _scan(args[i:], _GH_MERGE)
        return [_first_line(value) for key, value in found if key == "subject"]
    options = _GH_TITLE_COMMANDS.get((group or "", action or ""))
    if options is None:
        return []
    found, _ = _scan(args[i:], options)
    return [_unwrap(value) for key, value in found if key == "title"]


def _read_positional(args: list[str], start: int) -> tuple[str | None, int]:
    """The next word that is no option, and the index after it."""
    i = start
    while i < len(args):
        if args[i] in _GH_GLOBAL_VALUE_OPTIONS:
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            return args[i], i + 1
    return None, i


def _scan(args: list[str], options: _Options) -> tuple[list[tuple[str, str]], list[str]]:
    """Every value-taking option with its value, in order, and the positional words. A value is consumed with its
    option, so a body that reads like an option is never taken for one; an unknown option counts as a switch."""
    found: list[tuple[str, str]] = []
    positional: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            positional.extend(args[i:])
            break
        if arg.startswith("--"):
            name, eq, value = arg[2:].partition("=")
            key = _match_long(name, options)
            if key is None:
                continue
            if not eq:
                if i >= len(args):
                    break
                value, i = args[i], i + 1
            found.append((key, value))
        elif arg.startswith("-") and len(arg) > 1:
            for k, letter in enumerate(arg[1:], start=1):
                key = options.shorts.get(letter)
                if key is None:
                    continue
                value = arg[k + 1 :]
                if value and not options.git:
                    value = value.removeprefix("=")
                elif not value and i < len(args):
                    value, i = args[i], i + 1
                found.append((key, value))
                break
        else:
            positional.append(arg)
    return found, positional


def _match_long(name: str, options: _Options) -> str | None:
    if name in options.longs:
        return options.longs[name]
    if not options.git or len(name) < 2:
        return None
    matches = {key for long, key in options.longs.items() if long.startswith(name)}
    return matches.pop() if len(matches) == 1 else None


def _unwrap(value: str) -> str:
    """The text a `$(cat <<'EOF' … EOF)` substitution or a $'…' string would yield; any other value as written."""
    match = _HEREDOC_SUBSTITUTION_RE.match(value.strip())
    if match:
        return match.group(3)
    # The lexer keeps the $ of $'…' before its text; Bash drops it and turns \n into a newline.
    if re.match(r"\$[^\w({]", value):
        return value[1:].replace("\\n", "\n")
    return value


def _first_line(value: str) -> str:
    text = _unwrap(value).lstrip("\n")
    return text.split("\n", 1)[0]


@dataclass(frozen=True)
class _Text:
    text: str
    known: bool
    """False when the shell or a file the guard cannot read fills it in: it may name an issue."""


def find_missing_issue_refusal(
    conn: sqlite3.Connection,
    config: Config,
    command: str,
    cwd: str | None,
    read_repo: RepoReader | None = None,
    read_files: bool = True,
) -> str | None:
    """Why a gh pr create, or a gh pr edit of a PR's body (or title, under pr_issue_in_title_or_branch), would leave a
    review_org PR naming no issue in its branch, title or body (under that setting: branch or title), or naming only
    issues in no Linear project (linear_require_project), or aimed at a base other than main or a release branch; None
    when it is fine or the guard cannot tell. read_files is False where the command runs on another machine: a body
    file there is not read here."""
    if not config.issue_prefixes or not config.review_org or "gh" not in command:
        return None
    for call in _list_gh_calls(command, cwd, read_repo):
        refusal = _check_pr_issue(
            conn,
            config,
            call.args,
            call.env,
            call.directory,
            read_repo or read_repo_facts,
            command if read_files else "",
            call.branch_moved,
        )
        if refusal:
            return refusal
    return None


@dataclass(frozen=True)
class _GhCall:
    args: list[str]
    env: dict[str, str]
    directory: str | None
    branch_moved: bool
    # A git command before it may change what the branch holds after the guard read its files.
    files_changed: bool = False


# git commands that leave the branch's commits, index and working tree as they are.
_READ_ONLY_GIT = frozenset(
    {"push", "fetch", "status", "log", "diff", "show", "rev-parse", "ls-files", "remote", "config"}
)


def _read_git_command(tokens: list[str]) -> str | None:
    """git's command word: the first word after git that is not an option or an option's value."""
    words = iter(tokens[1:])
    for word in words:
        if word in ("-C", "-c"):
            next(words, None)
        elif not word.startswith("-"):
            return word
    return None


def _list_gh_calls(command: str, cwd: str | None, read_repo: RepoReader | None = None) -> list[_GhCall]:
    """Each gh command's arguments, its env prefix and the directory it runs in, when a leading cd surely set it.
    With a host's reader, a ~ is the home there."""
    home = read_repo.home if isinstance(read_repo, HostRepoReader) else os.path.expanduser("~")
    calls: list[_GhCall] = []
    directory = cwd
    branch_moved = False
    files_changed = False
    depth = 0
    leading_cds = True
    prefixes: list[list[str]] = []
    for index, (tokens, joined_by) in enumerate(segment_command(command, prefixes=prefixes, redirections=[])):
        depth += {"(": 1, ")": -1}.get(joined_by, 0)
        while tokens and tokens[0] in SHELL_KEYWORDS:
            tokens = tokens[1:]
        if not tokens:
            continue
        if tokens[0] == "cd":
            # Only a cd that surely ran and still holds: one of the cds the command starts with, outside a subshell.
            sure = leading_cds and depth == 0 and joined_by in (";", "&&", "\n")
            directory = _change_dir(directory, tokens[1:], home) if sure else None
            continue
        leading_cds = False
        if tokens[0] == "git":
            branch_moved = branch_moved or any(word in ("checkout", "switch", "branch") for word in tokens[1:])
            files_changed = files_changed or _read_git_command(tokens) not in _READ_ONLY_GIT
        elif tokens[0] == "gh":
            env = dict(w.split("=", 1) for w in prefixes[index] if "=" in w)
            calls.append(_GhCall(tokens[1:], env, directory, branch_moved, files_changed))
    return calls


def _check_pr_issue(
    conn: sqlite3.Connection,
    config: Config,
    args: list[str],
    env: dict[str, str],
    directory: str | None,
    read_repo: RepoReader,
    command: str,
    branch_moved: bool,
) -> str | None:
    """command: the whole text, to tell a body file it may write first; empty where files are not read."""
    found, positional = _scan(args, _GH_ISSUE_PR)
    if positional[:1] != ["pr"] or len(positional) < 2 or positional[1] not in ("create", "new", "edit"):
        return None
    if any(a in ("-h", "--help") for a in args):
        return None
    values: dict[str, list[str]] = {}
    for key, value in found:
        values.setdefault(key, []).append(value)
    facts = read_repo(directory) if directory else None
    repo = _read_repo(values.get("repo", [])[-1:] or [env.get("GH_REPO", "")], facts)
    selector = positional[2:3]
    if positional[1] == "edit" and selector and (url := _PR_URL_RE.search(selector[0])):
        repo = str(url.group(1))
    if repo is None:
        return None
    if refusal := _check_pr_base(config, repo, values.get("base")):
        return refusal
    if not needs_issue(config, repo):
        return None
    title = _read_value(values.get("title"))
    body = _read_body(values, directory, command)
    backport = any(is_backport_base(config.backport_bases, b) for b in values.get("base", [])[-1:])
    # The review page reads an issue key only from the title and branch: one only in the body shows no project.
    in_title = config.pr_issue_in_title_or_branch and not backport
    if positional[1] == "edit":
        return _check_pr_edit(conn, config, repo, selector, None if branch_moved else facts, values, title, body)
    if in_title:
        body = _Text("", True)
    head_values = values.get("head")
    checkout_branch = facts.branch if facts and not branch_moved else None
    head = head_values[-1].rpartition(":")[2] if head_values else checkout_branch
    if names_issue(config.issue_prefixes, head or "", title.text, body.text):
        if not config.linear_require_project or backport or not title.known:
            return None
        # Only the keys the review page reads: a body key's project never shows there.
        return _find_projectless_issue_refusal(config, find_issue_keys(config, f"{head or ''} {title.text}"))
    if head is None or _is_shell_value(head) or not (title.known and body.known):
        return None
    if in_title:
        return map_missing_issue_to_refusal(config, f"its branch {head} or title", False, in_title)
    fill = any(a in _GH_FILL for a in args) and not (values.get("body") or values.get("body-file"))
    return map_missing_issue_to_refusal(config, f"its branch {head}, title or body", fill)


def _find_projectless_issue_refusal(config: Config, keys: set[str]) -> str | None:
    """None when one of the issues is in a Linear project, or when Linear cannot be asked."""
    from bridge.enrich import read_linear_key
    from bridge.issue_sync import LinearApi, LinearError
    from bridge.project_owner import LINEAR_CHECK_TIMEOUT_S

    api_key, _ = read_linear_key(config)
    if api_key is None or not keys:
        return None
    try:
        projects = LinearApi(api_key, LINEAR_CHECK_TIMEOUT_S).fetch_issue_projects(sorted(keys))
    except LinearError:
        return None
    if any(projects.values()):
        return None
    return (
        f"bridge: no Linear project holds {' or '.join(sorted(keys))} (or Linear does not know it), so the review "
        f"page would show this PR under none. Put the issue in a project in Linear first (the connector's "
        f"save_issue or UpdateIssue with its project), or name an issue that has one in the title or branch."
    )


BACKPORT_ORDER_BUDGET_S = 3.5
"""The hook's own limit is 5 s."""


def find_early_backport_refusal(
    conn: sqlite3.Connection,
    config: Config,
    command: str,
    cwd: str | None,
    read_repo: RepoReader | None = None,
    read_files: bool = True,
) -> str | None:
    """Why a gh pr create onto a backport branch, or a gh pr edit that moves a PR there, comes before the PR it
    copies is merged or without the owner's order; None when it is fine or the setting is off."""
    if not config.backports_after_main or "gh" not in command:
        return None
    # Loaded here: only a create or edit onto a backport branch reads GitHub.
    from bridge.backport import find_backport_order_block, find_queued_backport_order_block, is_backport_base

    deadline = time.monotonic() + BACKPORT_ORDER_BUDGET_S
    for call in _list_gh_calls(command, cwd, read_repo):
        found, positional = _scan(call.args, _GH_ISSUE_PR)
        if positional[:1] != ["pr"] or len(positional) < 2 or positional[1] not in ("create", "new", "edit"):
            continue
        values: dict[str, list[str]] = {}
        for key, value in found:
            values.setdefault(key, []).append(value)
        base = _read_value(values.get("base", [])[-1:]).text
        if not is_backport_base(config.backport_bases, base) or any(a in ("-h", "--help") for a in call.args):
            continue
        facts = (read_repo or read_repo_facts)(call.directory) if call.directory else None
        repo = _read_repo(values.get("repo", [])[-1:] or [call.env.get("GH_REPO", "")], facts)
        number = 0
        if positional[1] == "edit":
            selector = positional[2] if len(positional) > 2 else ""
            if url := _PR_URL_RE.search(selector):
                repo, selector = str(url.group(1)), selector.rstrip("/").rpartition("/")[2]
            number = int(selector) if selector.isascii() and selector.isdigit() else 0
        title = _read_value(values.get("title"))
        body = _read_body(values, call.directory, command if read_files else "")
        head = (values.get("head") or [facts.branch if facts and facts.branch and not call.branch_moved else ""])[-1]
        if repo is None or (positional[1] == "edit" and not number):
            block = "the guard cannot tell which PR it is: name it as gh pr edit <number> --repo <owner/repo>"
        elif number:
            block = find_queued_backport_order_block(conn, config, repo, number, deadline, onto=base)
        else:
            block = find_backport_order_block(conn, config, repo, 0, title.text, body.text, head, base, deadline)
            if block and not (title.known and body.known):
                block += ". The title or body could not be read here (a $, a backtick or stdin): give plain text"
        if block:
            owner = config.owner_name
            return (
                f"bridge: no PR onto {base} yet: {block}. {owner[:1].upper()}{owner[1:]}'s rule: no backport "
                "branch, PR or merge before the PR it copies is in the default branch and without their order for that "
                "change, urgent or not."
            )
    return None


def _check_pr_base(config: Config, repo: str, bases: list[str] | None) -> str | None:
    """A review_org PR targets main, master or a release branch. One that builds on another PR joins a native GitHub
    stack through `gh stack link`, which creates it there, so GitHub retargets it to main once the PR below merges; a
    plain PR on another PR's branch only shows 'can be stacked'. Without --base the default branch is used."""
    if not bases or repo.partition("/")[0].casefold() != config.review_org.casefold():
        return None
    base = bases[-1]
    if base in ("main", "master") or base.startswith("release/") or _is_shell_value(base):
        return None
    return (
        f"bridge: base {base} is not main or a release/ branch. A PR goes to main; one that builds on another PR "
        f"joins a GitHub stack instead: `gh stack link <bottom PR or branch> … <your branch>` creates or links it."
    )


def _check_pr_edit(
    conn: sqlite3.Connection,
    config: Config,
    repo: str,
    selector: list[str],
    facts: RepoFacts | None,
    values: dict[str, list[str]],
    title: _Text,
    body: _Text,
) -> str | None:
    """Only an edit that replaces the body is judged: the body before it is not stored, so it may hold the key. With
    pr_issue_in_title_or_branch, one that replaces the title is judged too."""
    replaces_body = bool(values.get("body") or values.get("body-file"))
    if not (replaces_body or (config.pr_issue_in_title_or_branch and values.get("title"))):
        return None
    row = _find_queue_row(conn, repo, selector[0] if selector else (facts.branch if facts else None))
    if row is None or row["issue_missing"]:
        return None
    in_title = config.pr_issue_in_title_or_branch and not is_backport_base(config.backport_bases, str(row["base"]))
    # Under the title rule a body edit cannot drop the key; one on a title still without it waits for the poll's mark.
    if not (values.get("title") if in_title else (replaces_body and body.known)):
        return None
    new_title = title.text if values.get("title") else str(row["title"])
    named_body = "" if in_title else body.text
    if names_issue(config.issue_prefixes, str(row["head"]), new_title, named_body) or not title.known:
        return None
    pr = str(row["ref"]).removeprefix("pr:")
    if in_title:
        return map_missing_issue_to_refusal(config, f"{pr}'s branch {row['head']} or title", False, in_title)
    return map_missing_issue_to_refusal(config, f"{pr}'s branch {row['head']}, title or new body", False)


def find_restricted_path_refusal(
    conn: sqlite3.Connection,
    config: Config,
    command: str,
    cwd: str | None,
    conversation_id: str | None,
    read_repo: RepoReader | None = None,
    read_files: bool = True,
) -> str | None:
    """Why a gh pr create, or a gh pr edit of a PR's body, would open a PR changing another team's restricted path
    without a short why and the assistant's OK in its body; None when it is fine or the guard cannot tell. A create's
    files are the checkout's diff from its base, so read only where the command runs here; an edit's are the queue's."""
    if not config.restricted_paths or "gh" not in command:
        return None
    deadline = time.monotonic() + _GIT_DIFF_BUDGET_S
    for call in _list_gh_calls(command, cwd, read_repo):
        refusal = _check_pr_restricted(
            conn, config, call, conversation_id, read_repo or read_repo_facts, command if read_files else "", deadline
        )
        if refusal:
            return refusal
    return None


def _check_pr_restricted(
    conn: sqlite3.Connection,
    config: Config,
    call: "_GhCall",
    conversation_id: str | None,
    read_repo: RepoReader,
    command: str,
    deadline: float,
) -> str | None:
    found, positional = _scan(call.args, _GH_ISSUE_PR)
    if positional[:1] != ["pr"] or len(positional) < 2 or positional[1] not in ("create", "new", "edit"):
        return None
    if any(a in ("-h", "--help") for a in call.args):
        return None
    values: dict[str, list[str]] = {}
    for key, value in found:
        values.setdefault(key, []).append(value)
    replaces_body = bool(values.get("body") or values.get("body-file"))
    if positional[1] == "edit" and not replaces_body:
        return None
    # A create without one fills its body from commits the guard does not read: it is judged as empty.
    body = _read_body(values, call.directory, command)
    facts = read_repo(call.directory) if call.directory else None
    branch = facts.branch if facts and not call.branch_moved else None
    files: list[str] = []
    if positional[1] != "edit":
        closed_areas = _may_change_closed_area(config, call, values)
        if call.files_changed and closed_areas:
            return f"bridge: {_CHANGED_CREATE}"
        listed = _list_create_files(call, values, facts, read_repo, command, deadline)
        if listed is None:
            # A host reports only the checked-out branch's files, and a branch switch in the same command leaves
            # the files unknown here too: such a create would open its PR unread.
            if (not command or call.branch_moved) and closed_areas:
                return f"bridge: {_UNREAD_CREATE}"
            return None
        files, branch = listed
        # An unread body holds no waiver: the shell may turn the text the guard sees into another one.
        if closed := find_closed_area_block(conn, config, list_touched(config, files), body.text if body.known else ""):
            return f"bridge: {closed}" if body.known else f"bridge: {closed} {_UNREAD_BODY_HINT}"
        if not command:
            return None  # a host's create is judged for closed areas only, as the why-and-OK rule never read one
    if not body.known:
        return None
    if positional[1] == "edit":
        selector = positional[2] if len(positional) > 2 else branch
        repo = _read_repo(values.get("repo", [])[-1:] or [call.env.get("GH_REPO", "")], facts)
        if selector and (url := _PR_URL_RE.search(selector)):
            repo = str(url.group(1))
        row = _find_queue_row(conn, repo, selector) if repo else None
        if row is None:
            return None
        files = map_row_to_files(row)
        branch = str(row["head"])
    touched = list_touched(config, files)
    if not touched:
        return None
    surface = find_session_surface(conn, conversation_id)
    block = find_restricted_block(conn, config, touched, body.text, branch, surface)
    return f"bridge: {block}" if block else None


_CHANGED_CREATE = (
    "a closed area is configured, and a git command earlier in the same command (add, commit, checkout, pull…) may "
    "change the PR's files after the guard reads them. Commit and check out the PR's branch first, then run gh pr "
    "create on its own; an Area waiver line does not help in this form."
)
_UNREAD_CREATE = (
    "a closed area is configured, and this create's files could not be read: a git checkout, switch or branch earlier "
    "in the same command hides them, and on a worker host so does any branch but the checked-out one. Check the PR's "
    "branch out, then run gh pr create alone, with no --head naming another branch."
)
_UNREAD_BODY_HINT = (
    "This command's body could not be read here (a $ or backtick in it, or a file on a worker host): give it as a "
    "plain --body."
)


CLOSED_PATH_TIMEOUT_S = 2


def _may_change_closed_area(config: Config, call: _GhCall, values: dict[str, list[str]]) -> bool:
    """False only where the create's own repo neither has nor ever had a closed path; another repo it names, or a
    directory that is no git checkout here (a worker host's), may have one."""
    paths = [r.path for r in config.restricted_paths if r.refusal]
    if not paths or not call.directory:
        return bool(paths)
    info = read_git_info(os.path.realpath(call.directory))
    if info is None or any(os.path.exists(os.path.join(info.repo_root, p)) for p in paths):
        return True
    named = values.get("repo") or [v for v in [call.env.get("GH_REPO")] if v]
    if named and (info.repo is None or (_read_repo(named, None) or "").lower() != info.repo.lower()):
        return True
    try:
        listed = subprocess.run(
            ["git", "-C", call.directory, "rev-list", "-1", "--all", "--", *(f":(top){p}" for p in paths)],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=CLOSED_PATH_TIMEOUT_S,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return bool(listed.stdout.strip())


def _list_create_files(
    call: "_GhCall",
    values: dict[str, list[str]],
    facts: RepoFacts | None,
    read_repo: RepoReader,
    command: str,
    deadline: float,
) -> tuple[list[str], str | None] | None:
    """The files a gh pr create would open its PR with, and its branch; None when the guard cannot tell. Here git
    reads the checkout; for a host worker, its gbridge's report, counted from the default branch."""
    if call.directory is None or call.branch_moved:
        return None
    heads = values.get("head")
    head = heads[-1] if heads else None
    # A fork's branch (owner:branch) is not this checkout's.
    if (head and (":" in head or _is_shell_value(head))) or any(_is_shell_value(b) for b in values.get("base", [])):
        return None
    if command:
        listed = _list_changed_files(call.directory, values.get("base", [""])[-1], head, deadline)
    elif isinstance(read_repo, HostRepoReader) and facts and head in (None, facts.branch):
        reported = read_repo.read_changed_files(call.directory)
        listed = list(reported) if reported is not None else None
    else:
        return None
    return None if listed is None else (listed, head or (facts.branch if facts else None))


def _list_changed_files(directory: str, base: str, head: str | None, deadline: float) -> list[str] | None:
    """The files a PR from head onto base (the remote's default when empty) changes; None when git cannot tell.
    Without head, HEAD's commits, the index and the working tree count: a commit earlier in the same command is not
    made yet, and a revert not yet committed hides no committed file."""
    bases = [f"origin/{base}"] if base else ["origin/HEAD", "origin/main", "origin/master"]
    for ref in bases:
        spans = (
            [[f"{ref}...{head}"]]
            if head
            else [["--merge-base", ref], ["--cached", "--merge-base", ref], [f"{ref}...HEAD"]]
        )
        found: list[str] = []
        for span in spans:
            try:
                done = subprocess.run(
                    ["git", "-C", directory, "diff", "--name-only", "-z", "--no-renames", "--no-relative", *span, "--"],
                    capture_output=True,
                    text=True,
                    timeout=max(0.1, deadline - time.monotonic()),
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            if done.returncode != 0:
                break
            found += [name for name in done.stdout.split("\0") if name and name not in found]
        else:
            return found
    return None


def find_colleague_reply_refusal(
    conn: sqlite3.Connection, config: Config, command: str, cwd: str | None, read_repo: RepoReader | None = None
) -> str | None:
    """Why a comment, review or thread reply on a review_org PR would answer a colleague's comment no call handles
    yet: a reply in its thread, or anything posted on the PR outside a thread. As of the queue's last read of GitHub;
    None when the guard cannot tell which PR or thread."""
    if not config.review_org or "gh" not in command:
        return None
    for call in _list_gh_calls(command, cwd, read_repo):
        target = _map_gh_call_to_answer(conn, call, read_repo or read_repo_facts)
        if target is None:
            continue
        ref, thread = target
        if ref.removeprefix("pr:").partition("/")[0].casefold() != config.review_org.casefold():
            continue
        row = conn.execute(
            "SELECT ref FROM review_prs WHERE lower(ref) = ? AND closed_at IS NULL", (ref.lower(),)
        ).fetchone()
        if row is None:
            continue
        ref = str(row["ref"])
        if refusal := _check_colleague_answer(conn, config, ref, thread):
            return refusal
    return None


def _map_gh_call_to_answer(
    conn: sqlite3.Connection, call: _GhCall, read_repo: RepoReader
) -> tuple[str, str | None] | None:
    """(the PR's ref, the inline comment replied to or None for a post outside any thread) of a gh command that
    posts on a PR; None for any other command or one whose PR, thread or body the guard cannot read."""
    if any(a in ("-h", "--help") or a.startswith("--delete-last") for a in call.args):
        return None
    if call.args[:1] == ["api"]:
        return _map_api_call_to_answer(call, read_repo)
    found, positional = _scan(call.args, _GH_PR_ANSWER)
    if positional[:1] != ["pr"] or positional[1:2] not in (["comment"], ["review"]):
        return None
    keys = {key for key, _ in found}
    if positional[1] == "review" and not keys & {"body", "body-file"}:
        return None
    facts = read_repo(call.directory) if call.directory else None
    repo = _read_repo([v for k, v in found if k == "repo"][-1:] or [call.env.get("GH_REPO", "")], facts)
    branch = facts.branch if facts and not call.branch_moved else None
    selector = positional[2] if len(positional) > 2 else branch
    if repo is None and selector and (url := _PR_URL_RE.search(selector)):
        repo = str(url.group(1))
    row = _find_queue_row(conn, repo, selector) if repo else None
    return (str(row["ref"]), None) if row is not None else None


def _map_api_call_to_answer(call: _GhCall, read_repo: RepoReader) -> tuple[str, str | None] | None:
    found, positional = _scan(call.args[1:], _GH_API)
    if not positional:
        return None
    path = positional[0]
    if "{owner}" in path or "{repo}" in path:
        facts = read_repo(call.directory) if call.directory else None
        current = _read_repo([call.env.get("GH_REPO", "")], facts)
        if current is None:
            return None
        owner, _, name = current.partition("/")
        path = path.replace("{owner}", owner).replace("{repo}", name)
    match = _API_ANSWER_RE.fullmatch(path)
    fields = [v for k, v in found if k in ("field", "raw-field")]
    has_input = any(k == "input" for k, _ in found)
    methods = [v.upper() for k, v in found if k == "method"]
    method = methods[-1] if methods else ("POST" if fields or has_input else "GET")
    if match is None or method != "POST" or _is_shell_value(path):
        return None
    repo, group, number, kind, replied_to = match.groups()
    ref = f"pr:{repo}#{number}"
    if replied_to:
        return ref, f"p{replied_to}"
    named = dict(v.split("=", 1) for v in fields if "=" in v)
    if group == "pulls" and kind == "comments":
        parent = named.get("in_reply_to", "")
        return (ref, f"p{parent}") if not has_input and parent.isdigit() else None
    # With --input the fields go to the query string and the file is the body.
    if group == "pulls" and (has_input or not named.get("body")):
        return None
    return ref, None


def _check_colleague_answer(conn: sqlite3.Connection, config: Config, ref: str, thread: str | None) -> str | None:
    pending = list_unhandled_colleague_comments(conn, ref)
    if thread is not None:
        replied = conn.execute(
            "SELECT comment_id, parent_id FROM review_comments WHERE ref = ? AND comment_id = ?", (ref, thread)
        ).fetchone()
        if replied is None:
            return None
        root = replied["parent_id"] or replied["comment_id"]
        pending = [e for e in pending if root in (e["comment_id"], e["parent_id"])]
    if not pending:
        return None
    first = pending[0]
    url = first["url"]
    if first["status"] == SUBSTANTIVE:
        how = f"it requests changes: `guild comment draft {url}`"
    else:
        how = (
            f'`guild comment small {url} "what I did"` if it is a typo, rename or factual question; '
            f"else `guild comment draft {url}`"
        )
    more = f" ({len(pending) - 1} more like it on this PR: `guild comment list`)" if len(pending) > 1 else ""
    return (
        f"bridge: {first['author']}'s comment {url} is not handled: {how} ({config.owner_name} chooses; bridge "
        f"posts).{more}"
    )


def map_missing_issue_to_refusal(config: Config, where: str, fill: bool, in_title: bool = False) -> str:
    keys = ", ".join(f"{p}-…" for p in config.issue_prefixes)
    team = config.issue_prefixes[0]
    filled = " With --fill only the branch name is read, not the commit messages: pass --body as well." if fill else ""
    put = f"'Fixes {team}-N' in the body"
    if in_title:
        put = f"'{team}-N: ' at the start of the title (and {put} when it finishes the issue)"
    return (
        f"bridge: this PR names no issue ({keys}) in {where}; its CI needs one. Find or create one first: "
        f'`guild linear search "<words>"` / `guild linear create --team {team} --title "…"`, then put '
        f"{put}.{filled}"
    )


def _change_dir(directory: str | None, args: list[str], home: str | None) -> str | None:
    if not args:
        return home
    if len(args) != 1 or args[0] == "-" or _is_shell_value(args[0]):
        return None
    path = args[0]
    if path == "~" or path.startswith("~/"):
        if home is None:
            return None
        path = home + path[1:]
    elif path.startswith("~"):
        return None
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(directory, path)) if directory else None


def _read_repo(values: list[str], facts: RepoFacts | None) -> str | None:
    value = values[-1] if values else ""
    if _is_shell_value(value):
        return None
    if not value:
        return facts.repo if facts else None
    return value.removeprefix("https://").removeprefix("github.com/").strip("/")


def _read_value(values: list[str] | None) -> _Text:
    if not values:
        return _Text("", True)
    text = _unwrap(values[-1])
    return _Text(text, not _is_shell_value(text))


def _read_body(values: dict[str, list[str]], directory: str | None, command: str) -> _Text:
    files = values.get("body-file")
    if not files:
        return _read_value(values.get("body"))
    name = files[-1]
    # Named twice, the command may write it before gh reads it.
    if name == "-" or not command or _is_shell_value(name) or command.count(name) > 1:
        return _Text("", False)
    path = os.path.expanduser(name)
    if not os.path.isabs(path):
        if directory is None:
            return _Text("", False)
        path = os.path.join(directory, path)
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            return _Text(file.read(_BODY_FILE_MAX_BYTES), True)
    except OSError:
        return _Text("", False)


def _find_queue_row(conn: sqlite3.Connection, repo: str, selector: str | None) -> sqlite3.Row | None:
    if not selector or _is_shell_value(selector):
        return None
    number = selector.lstrip("#")
    if match := _PR_URL_RE.search(selector):
        repo, number = str(match.group(1)), str(match.group(2))
    if number.isdigit():
        ref = f"pr:{repo}#{number}"
        return conn.execute(
            "SELECT * FROM review_prs WHERE lower(ref) = ? AND closed_at IS NULL", (ref.lower(),)
        ).fetchone()
    return conn.execute(
        "SELECT * FROM review_prs WHERE lower(repo) = ? AND head = ? AND closed_at IS NULL", (repo.lower(), selector)
    ).fetchone()


def _is_shell_value(text: str) -> bool:
    return "$" in text or "`" in text


_GH_TEXT_COMMANDS = frozenset(
    (group, action) for group in ("pr", "issue") for action in ("create", "new", "edit", "comment")
) | {("pr", "review")}
_API_COMMENTS_RE = re.compile(r"/(?:comments|reviews)(?:/\d+(?:/replies)?)?/?(?:\?.*)?$")


_GH_RELEASE = _Options(
    {
        "repo": "repo", "title": "title", "notes": "body", "notes-file": "body-file", "target": "target",
        "discussion-category": "discussion-category", "notes-start-tag": "notes-start-tag",
    },
    {"R": "repo", "t": "title", "n": "body", "F": "body-file"},
)  # fmt: skip
_GH_WRITE_ACTIONS = {
    "pr": ("create", "new", "edit", "comment", "review"),
    "issue": ("create", "new", "edit", "comment"),
    "release": ("create", "new", "edit"),
}
_GH_URL_REPO_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues|releases)/")
_API_REPO_RE = re.compile(r"(?:^|\.com/|^/)repos/([\w.-]+/[\w.-]+)")
_GATE_HIT_RE = re.compile(r"^(PRIVATE|PATTERN)  commit message:(\d+): (?:([\w-]+) )?", re.M)
_LEAK_GATE = "scripts/leak-gate.py"
_LEAK_GATE_TIMEOUT_S = 2.0


def find_leak_refusal(conn: sqlite3.Connection | None, command: str, cwd: str) -> str | None:
    """Why a gh command would send GitHub text that its repo's leak-gate refuses, or that cannot be read to check;
    None when it is fine or no known checkout of the repo has the gate configured. conn finds the checkouts of a repo
    other than the one the command runs in."""
    if "gh" not in command:
        return None
    for call in _list_gh_calls(command, cwd):
        if any(a in ("-h", "--help") for a in call.args):
            continue
        written = _read_gh_written_texts(call, command)
        if written is None:
            continue
        repo, texts = written
        root = _find_gated_checkout(conn, repo, call.directory or cwd)
        if root is None:
            continue
        if not all(text.known for _, text in texts):
            return (
                f"bridge: {root} has a leak-gate, and the text of this gh command cannot be read to check it (stdin, "
                "a shell variable, backticks or substitution, or a file that is missing or written by the same "
                "command). Write the text to a file first, then pass it by path: --body-file <file>, or for gh api "
                "-F body=@<file>."
            )
        if problems := _run_leak_gate(root, texts):
            return (
                f"bridge: the leak-gate of {root} refuses this text before it reaches GitHub: {problems}. Reword it; "
                f"`python3 {_LEAK_GATE} --commit-msg <file>` in that checkout shows the matched words."
            )
    return None


def _read_gh_written_texts(call: _GhCall, command: str) -> tuple[str | None, list[tuple[str, _Text]]] | None:
    """The repo a gh command names (None: the one it runs in) and the titles and bodies it writes there; None for a
    command that writes none."""
    texts: list[tuple[str, _Text]] = []
    group, i = _read_positional(call.args, 0)
    if group == "api":
        found, positional = _scan(call.args[i:], _GH_API)
        if not positional or [v.upper() for k, v in found if k == "method"][-1:] in (["GET"], ["HEAD"]):
            return None
        for key, value in found:
            name, eq, text = value.partition("=")
            if key == "input":
                payload = _read_written_text({"body-file": [value]}, call, command)
                texts.append(("input", _Text(_decode_json_strings(payload.text), payload.known)))
            elif key in ("field", "raw-field") and eq and (name in ("title", "body") or name.endswith("[body]")):
                from_file = key == "field" and text.startswith("@")
                values = {"body-file": [text[1:]]} if from_file else {"body": [text]}
                texts.append((name, _read_written_text(values, call, command)))
        path = _API_REPO_RE.search(positional[0])
        repo = path.group(1) if path else _read_repo([call.env.get("GH_REPO", "")], None)
    else:
        action, _ = _read_positional(call.args, i)
        if action not in _GH_WRITE_ACTIONS.get(group or "", ()):
            return None
        options = _GH_RELEASE if group == "release" else _GH_PR_ANSWER if action == "review" else _GH_ISSUE_PR
        found, positional = _scan(call.args, options)
        values: dict[str, list[str]] = {}
        for key, value in found:
            values.setdefault(key, []).append(value)
        if "title" in values:
            texts.append(("title", _read_written_text({"body": values["title"]}, call, command)))
        if "body" in values or "body-file" in values:
            texts.append(("body", _read_written_text(values, call, command)))
        url = next((m for word in positional if (m := _GH_URL_REPO_RE.search(word))), None)
        named = values.get("repo", [])[-1:] or [call.env.get("GH_REPO", "")]
        repo = url.group(1) if url else _read_repo(named, None)
    return (repo, texts) if texts else None


def _read_written_text(values: dict[str, list[str]], call: _GhCall, command: str) -> _Text:
    text = _read_body(values, call.directory, command)
    inline = "" if "body-file" in values else values["body"][-1].strip()
    # Under a quoted delimiter the shell expands nothing, so backticks and $ in a heredoc are the text itself.
    if (heredoc := _HEREDOC_SUBSTITUTION_RE.match(inline)) and heredoc.group(1):
        return _Text(text.text, True)
    return text


def _decode_json_strings(text: str) -> str:
    """The string values of a JSON text, one after another, so an escaped character is checked as GitHub stores it; a
    text that is no JSON as it is."""
    try:
        pending: list[object] = [json.loads(text)]
    except ValueError:
        return text
    strings: list[str] = []
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            strings.append(node)
        elif isinstance(node, dict):
            pending += reversed(list(cast(dict[str, object], node).values()))
        elif isinstance(node, list):
            pending += reversed(cast(list[object], node))
    return "\n".join(strings)


def _find_gated_checkout(conn: sqlite3.Connection | None, repo: str | None, directory: str) -> str | None:
    """A checkout of repo (the directory's own when None) that has the leak-gate configured."""
    facts = read_repo_facts(directory)
    own_repo = facts.repo if facts else None
    wanted = (repo or own_repo or "").casefold()
    roots = [facts.repo_root] if facts and (repo is None or wanted == (own_repo or "").casefold()) else []
    if conn is not None and wanted:
        rows = conn.execute(
            "SELECT repo_root FROM instances WHERE lower(repo) = ? AND repo_root IS NOT NULL "
            "GROUP BY repo_root ORDER BY max(last_observed_at) DESC",
            (wanted,),
        )
        roots += [str(row[0]) for row in rows]
    return next((root for root in roots if _has_leak_gate(root)), None)


def _has_leak_gate(root: str) -> bool:
    if not os.path.isfile(os.path.join(root, _LEAK_GATE)):
        return False
    if os.environ.get("GUILD_LEAK_DIR"):
        return True
    try:
        configured = subprocess.run(
            ["git", "-C", root, "config", "--get", "guild.leakDir"], capture_output=True, text=True, timeout=1
        )
    except subprocess.TimeoutExpired:
        # The gate then runs, and refuses by itself when it has no list.
        return True
    return bool(configured.stdout.strip())


def _run_leak_gate(root: str, texts: list[tuple[str, _Text]]) -> str:
    """The gate's findings as places and kinds, never the matched words, which may be secret; empty when clean."""
    deadline = time.monotonic() + _LEAK_GATE_TIMEOUT_S
    problems: list[str] = []
    for name, text in texts:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt") as file:
            # The gate reads the file as a commit message and skips lines starting with #, as markdown headings do.
            file.write(
                "".join(f" {line}\n" if line.startswith("#") else f"{line}\n" for line in text.text.splitlines())
            )
            file.flush()
            try:
                done = subprocess.run(
                    [sys.executable, "-I", _LEAK_GATE, "--commit-msg", file.name],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    timeout=max(0.1, deadline - time.monotonic()),
                )
            except (OSError, subprocess.TimeoutExpired):
                return "the gate did not finish, so nothing was checked"
        if done.returncode == 0:
            continue
        hits = [
            f"{name} line {line}: {'a private word' if label == 'PRIVATE' else f'pattern {kind}'}"
            for label, line, kind in _GATE_HIT_RE.findall(done.stdout)
        ]
        if not hits:
            return f"the gate failed (exit {done.returncode}): {done.stderr.strip().splitlines()[-1:]}"
        problems += hits
    return "; ".join(dict.fromkeys(problems))


def find_unsourced_owner_refusal(
    config: Config, tool: str, tool_input: dict[str, object], cwd: str | None, read_files: bool = True
) -> str | None:
    """A PR, issue or comment body, or a Linear issue or comment, that says the owner decided something with no
    source. read_files is False where the command runs on another machine: a body file there is not read here."""
    texts: list[str] = []
    if tool in LINEAR_WRITE_TOOLS:
        texts = [value for value in tool_input.values() if isinstance(value, str)]
        for field in ("title", "description"):
            if isinstance(tool_input.get(field), list):
                texts += _list_linear_texts(tool_input[field], ("set", "prepend", "append", "replace", "patch"))
    elif tool == "Bash" and isinstance(command := tool_input.get("command"), str) and "gh" in command:
        texts = [text for call in _list_gh_calls(command, cwd) for text in _read_gh_texts(call, command, read_files)]
    if unsourced := find_unsourced_owner_words("\n\n".join(texts), config.owner_names):
        return map_owner_words_to_refusal(unsourced, config.owner_name)
    return None


def _read_gh_texts(call: _GhCall, command: str, read_files: bool) -> list[str]:
    if call.args[:1] == ["api"]:
        found, positional = _scan(call.args[1:], _GH_API)
        if not positional or not _API_COMMENTS_RE.search(positional[0]):
            return []
        fields = ((key, value.partition("=")) for key, value in found if key in ("field", "raw-field"))
        # Only -F/--field reads @file; -f/--raw-field sends "@Sam …" as written.
        return [
            _unwrap(value)
            for key, (name, eq, value) in fields
            if name == "body" and eq and not (key == "field" and value.startswith("@"))
        ]
    # A review's -r and -a are switches; in the issue and PR schema they take a value and would swallow --body.
    found, positional = _scan(call.args, _GH_PR_ANSWER)
    if positional[:2] != ["pr", "review"]:
        found, positional = _scan(call.args, _GH_ISSUE_PR)
    if tuple(positional[:2]) not in _GH_TEXT_COMMANDS:
        return []
    values: dict[str, list[str]] = {}
    for key, value in found:
        values.setdefault(key, []).append(value)
    body = _read_body(values, call.directory, command if read_files else "")
    return [_read_value(values.get("title")).text, body.text]
