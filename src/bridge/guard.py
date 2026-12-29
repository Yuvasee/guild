import fnmatch
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import dropwhile, pairwise
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from bridge.agent_prefix import ROBOT
from bridge.claims import Holder, map_row_to_holder
from bridge.config import AUTONOMY_DEFAULTS, Config, state_dir
from bridge.db import transaction
from bridge.gitinfo import RepoFacts, read_repo_facts
from bridge.procinfo import process_start_ms
from bridge.registry import PROC_START_TOLERANCE_MS

# Every hook loads this module, so backport, review_deps and review_github load inside the merge checks that use them.
if TYPE_CHECKING:
    from bridge.review_github import LiveMergeFacts

# Shell-glob fragments for the hook's fast gate; spacing and `git -C dir push` must still reach Python.
PUSH_TRIGGER = "git*push"
DEFAULT_TRIGGERS = (
    PUSH_TRIGGER, "gh*pr*merge", "gh*pr*close", "gh*pr*update-branch", "gh*api*merge", "gh*api*pulls", "gh*api*issues",
    "gh*api*graphql", "gh*api*git/refs", "gh*stack*merge",
)  # fmt: skip
PUSH, MERGE, CLOSE, COMMAND = "push", "merge", "close", "command"
# Also the action of a target that names a whole stack, until map_stack_targets_to_pr_targets reads its PRs.
STACK_MERGE = "gh stack merge"
# A push or merge the guard would judge, written so it cannot: refused, to be written plainly.
WRAPPED = "wrapped"
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", "\n", ";;", "|&"})
_PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_API_PULL_RE = re.compile(r"(?:^|/)repos/([^/\s]+)/([^/\s]+)/(pulls|issues)/([^/\s?]+)(/[^?\s]*)?")
_API_BRANCH_WRITE_RE = re.compile(r"(?:^|/)repos/[^/\s]+/[^/\s]+/(?:merges|git/refs|contents)(?:[/?]|$)")
_API_BRANCH_PATH_RE = re.compile(r"(?:^|/)repos/([\w.-]+)/([\w.-]+)/(merges|git/refs|contents)(/[^?\s]*)?")
_GRAPHQL_MUTATION_RE = re.compile(r"\bmutation\b", re.IGNORECASE)
# A state set through updatePullRequest or updateIssue may close the PR, also from a variable the guard cannot see.
_GRAPHQL_STATE_UPDATE_RE = re.compile(r"\bupdate(?:PullRequest|Issue)\s*\([^)]*(?:state|\$)", re.IGNORECASE)
_GRAPHQL_BRANCH_WRITE_RE = re.compile(
    r"\b(?:createRef|updateRefs?|deleteRef|createCommitOnBranch|updatePullRequestBranch)\b", re.IGNORECASE
)
_BRACE_EXPANSION_RE = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
_QUOTED_TILDE_RE = re.compile(r"[\"'\\]~|~[^/\s]*[\"'\\]")
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A redirection word: optional fd (or & for both outputs), operator, then its target unless that is the next word.
_REDIRECTION_RE = re.compile(r"(?:\d+|&)?(?:>>?|>\||<>?|>&|<&)(?!<)(.*)", re.DOTALL)
_TIMEOUT_DURATION_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")
# Variables that make git or gh act on another repo, config or program than the checkout's own.
REPO_ENV_RE = re.compile(
    r"^(GH_REPO|GH_HOST|GH_CONFIG_DIR|GIT_DIR|GIT_WORK_TREE|GIT_COMMON_DIR|GIT_NAMESPACE|GIT_EXEC_PATH|GIT_CONFIG\w*"
    r"|HOME|XDG_CONFIG_HOME|PATH)="
)
_HARMLESS_ENV_RE = re.compile(
    r"^(GIT_TERMINAL_PROMPT|GH_PROMPT_DISABLED|NO_COLOR|CLICOLOR\w*|TERM|LANG|LC_\w+|TZ|GIT_AUTHOR_\w+"
    r"|GIT_COMMITTER_\w+|GIT_TRACE\w*|GH_DEBUG|HUSKY\w*|SKIP|PRE_COMMIT\w*)=|^(GIT_EDITOR|GIT_SEQUENCE_EDITOR|EDITOR"
    r"|VISUAL|GIT_PAGER|GH_PAGER|PAGER)=[\w./-]*$"
)
_QUOTING_RE = re.compile(r"[\"'\\]")
_WRAPPERS = frozenset({"command", "env", "time", "nohup", "exec", "nice", "stdbuf", "caffeinate", "watch", "parallel"})
# Wrapper options that take the next word, so it is not read as the program.
_WRAPPER_VALUE_OPTIONS = {
    "env": re.compile(r"-[i0v]*[uC]|--(?:unset|chdir)"),
    "nice": re.compile(r"-n|--adjustment"),
    "exec": re.compile(r"-[cl]*a"),
    "stdbuf": re.compile(r"-[ioe]"),
    "caffeinate": re.compile(r"-[dimsu]*[tw]"),
    "watch": re.compile(r"-[bcdeghptx]*[nq]|--(?:interval|equexit)"),
    "parallel": re.compile(r"-[jSNLI]|--(?:jobs|sshlogin|max-args|max-lines|replace)"),
}
SSH_VALUE_OPTIONS = frozenset(
    {"-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R",
     "-S", "-W", "-w"}
)  # fmt: skip
SHELL_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "case", "esac", "select", "function",
     "{", "}", "!", "[[", "]]", "coproc"}
)  # fmt: skip
# Programs that never run their arguments or input as code.
_INERT_COMMANDS = frozenset(
    {"echo", "printf", "true", "false", ":", "test", "[", "ls", "pwd", "cat", "head", "tail", "wc", "grep", "egrep",
     "fgrep", "uniq", "cut", "tr", "diff", "cmp", "jq", "sleep", "date", "which", "basename", "dirname",
     "realpath", "readlink", "stat", "du", "df", "mkdir", "touch", "cp", "mv", "rm", "ln", "chmod", "tee", "wait",
     "exit", "bridge", "gbridge"}
)  # fmt: skip
GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"})
# `git -c` keys that neither route a push nor run a program.
_HARMLESS_CONFIG = ("user.", "color.", "advice.")
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
# env -S and its forms, with env already stripped: the string it splits into a command.
_ENV_SPLIT_RE = re.compile(r"(?:-[a-zA-Z0-9]*S|--split-string=?)(.*)", re.DOTALL)
# Programs that run the command in their words, after their options; each option matched takes the next word.
# Wrapper options after which no plain command follows: env -S splits a string, command -v only names the program.
_WRAPPER_STOPS = {"env": _ENV_SPLIT_RE, "command": re.compile(r"-[p]*[vV].*")}
_COMMAND_RUNNERS = {
    "xargs": re.compile(r"-[0oprtx]*[nIJLPRSsdEa]"),
    "sudo": re.compile(
        r"-[A-Za-z]*[CDghpRrTtUu]|--(?:chdir|close-from|group|host|prompt|chroot|role|command-timeout|type|other-user|user)"
    ),
}
_FIND_EXECS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_SCRIPT_VALUE_OPTIONS = frozenset({"-c", "--command", "-t", "-T", "-F", "-B", "-I", "-O", "-E", "-m"})
# A remote named by url: scheme://, or scp-like host:path, which a remote name never is.
_URL_RE = re.compile(r"[a-z][a-z+]*://|[^/:]+:", re.IGNORECASE)
_GIT_REPO_OPTIONS = frozenset({"--git-dir", "--work-tree", "--namespace", "--exec-path", "--bare", "--super-prefix"})
_GIT_PLAIN_GLOBALS = frozenset(
    {"--no-pager", "-p", "-P", "--paginate", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects",
     "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-advice"}
)  # fmt: skip
# push, checkout and switch are read for their targets; the rest push nothing and run no command named in their
# arguments, rebase --exec apart.
_GIT_READ_SUBCOMMANDS = frozenset(
    {"add", "am", "apply", "blame", "branch", "cat-file", "checkout", "cherry", "cherry-pick", "clean", "clone",
     "commit", "describe", "diff", "fetch", "for-each-ref", "format-patch", "fsck", "gc", "grep", "help", "init", "log",
     "ls-files", "ls-remote", "ls-tree", "merge", "merge-base", "mv", "name-rev", "notes", "pull", "push",
     "range-diff", "rebase", "reflog", "reset", "restore", "rev-list", "rev-parse", "revert", "rm", "shortlog", "show",
     "show-ref", "stash", "status", "switch", "symbolic-ref", "tag", "var", "version", "worktree"}
)  # fmt: skip
# Options that make a read subcommand run a program named in the command, or hooks from a template; git also takes
# any unambiguous prefix of them.
_GIT_RUNNING_OPTIONS = ("--exec", "--upload-pack", "--receive-pack", "--open-files-in-pager", "--extcmd", "--template")
# Short options that do the same, by subcommand; they may sit inside a cluster such as -nO.
_GIT_RUNNING_SHORTS = {"grep": "O", "rebase": "x", "clone": "uc"}
_GH_INERT_GROUPS = frozenset(
    {"api", "auth", "browse", "cache", "gist", "help", "issue", "label", "release", "run", "search", "status",
     "version", "workflow"}
)  # fmt: skip
# Not checkout: it moves the branch a later merge reads.
_GH_PR_INERT = frozenset(
    {"merge", "close", "update-branch", "create", "new", "view", "list", "ls", "status", "checks", "diff", "comment",
     "edit", "review", "ready", "reopen", "lock", "unlock", "revert"}
)  # fmt: skip
_GH_REPO_INERT = frozenset({"view", "list", "clone", "fork", "create"})
_GH_STACK_INERT = frozenset({"merge", "view"})
_GH_MERGE_VALUE_OPTIONS = frozenset(
    {
        "-t",
        "--subject",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "--match-head-commit",
        "-A",
        "--author-email",
        "-c",
        "--comment",
    }
)
_GH_STACK_MERGE_VALUE_OPTIONS = frozenset({"--merge-method"})
# gh pr ready takes none but -R; gh pr edit's that take a value.
_GH_PR_EDIT_VALUE_OPTIONS = frozenset(
    {"-t", "--title", "-b", "--body", "-F", "--body-file", "-B", "--base", "-m", "--milestone", "--add-assignee",
     "--remove-assignee", "--add-label", "--remove-label", "--add-project", "--remove-project", "--add-reviewer",
     "--remove-reviewer"}
)  # fmt: skip
_GH_PR_EDIT_VALUE_SHORTS = frozenset("tbFBmR")
_GH_API_VALUE_SHORTS = frozenset("XfFHqtp")
# Short options of gh api, pr merge and pr close that take a value, which may look like -R.
_GH_VALUE_SHORTS = frozenset("XfFHqtpbAcR")
_GH_API_VALUE_LONGS = frozenset(
    {"--method", "--raw-field", "--field", "--header", "--input", "--jq", "--template", "--hostname", "--cache",
     "--preview", "--repo"}
)  # fmt: skip
GITHUB_STALE_S = 300
# The hook gets 5 s in all, and a hook that times out lets the command through.
MERGE_CHECK_BUDGET_S = 3.8
MERGE_FACTS_TIMEOUT_S = 3.0
MERGE_FACTS_MIN_S = 0.3
BODY_READ_TIMEOUT_S = 1.5
READ_AHEAD_THREADS = 20
NO_MERGE = "gh pr merge (merges nothing)"
"""Beside a `gh pr merge` target that only shows help or turns auto-merge off."""
_NO_MERGE_FLAGS = frozenset({"--disable-auto", "--help", "-h"})
READY = "ready"
HELD = "held"
HANDED_OVER = "handed over"
DRAFT = "a draft"
OWNER_COMMENTS_OPEN = "comments open"
COLLEAGUE_COMMENTS_OPEN = "colleague's comments open"
SLACK_QUESTION_OPEN = "waiting for a reply in Slack"
NOT_APPROVED = "not approved"
NOT_OWNER_REVIEWED = "not reviewed by the owner"
CI_RED = "CI red"
CI_PENDING = "CI pending"
CONFLICTS = "conflicts"
CONFLICTS_UNKNOWN = "conflicts not known yet"
BLOCKED_ON_GITHUB = "blocked on GitHub"
WAITS_ON_PR = "waits on another PR"
NOT_QUEUED = "not in the review queue"
_CI_RED_STATES = ("FAILURE", "ERROR")
_PUSH_FLAGS = frozenset(
    {"--porcelain", "--follow-tags", "--no-follow-tags", "--signed", "--no-signed", "--atomic", "--no-atomic",
     "--force", "--force-with-lease", "--no-force-with-lease", "--force-if-includes", "--no-force-if-includes",
     "--set-upstream", "--thin", "--no-thin", "--quiet", "--verbose", "--progress", "--no-progress", "--verify",
     "--no-verify", "--ipv4", "--ipv6", "--no-recurse-submodules"}
)  # fmt: skip


type RepoReader = Callable[[str], RepoFacts | None]


@dataclass(frozen=True)
class HostCheckout:
    directory: str
    """Where gbridge read it from: a directory the command runs in, resolved as the guard resolves it."""
    facts: RepoFacts
    real_root: str
    """facts.repo_root with symlinks resolved on the host."""
    empty_diffs: tuple[str, ...] = ()
    """For a push command: raw diffs of the empty files the checkout's branch adds, per remote commit it builds on."""
    changed_files: tuple[str, ...] | None = None
    """For a gh pr create: the files a PR from it would change since the default branch; None if unread."""
    workflow_lint: str = ""
    """For a push: what actionlint said of the workflow files the branch changes; "" when it passed or did not run."""


@dataclass(frozen=True)
class HostRepoReader:
    """A host worker's checkouts as its gbridge reported them: each known only for the directory it was read from, and
    only if it lies under a readable root; nothing elsewhere, since any other directory may hold a checkout of its own
    or be reached through a symlink."""

    checkouts: tuple[HostCheckout, ...]
    roots: tuple[str, ...]
    """The host directories whose checkouts the guard reads: the worker's mapped root and its own worktree."""
    home: str | None = None
    """The host's home, for a ~ in the command; None reads no ~ at all."""
    real_roots: tuple[str, ...] = ()
    """The roots with symlinks resolved, as gbridge found them on the host."""

    def __call__(self, directory: str) -> RepoFacts | None:
        path = PurePosixPath(os.path.normpath(directory))
        for checkout in self.checkouts:
            root = PurePosixPath(os.path.normpath(checkout.facts.repo_root))
            if PurePosixPath(os.path.normpath(checkout.directory)) != path or not (
                path == root or root in path.parents
            ):
                continue
            roots = (*self.roots, *self.real_roots)
            if _is_under(checkout.facts.repo_root, roots) and _is_under(checkout.real_root, roots):
                return checkout.facts
        return None

    def read_changed_files(self, directory: str) -> tuple[str, ...] | None:
        checkout = self._find_checkout(directory)
        return checkout.changed_files if checkout else None

    def _find_checkout(self, directory: str) -> HostCheckout | None:
        if self(directory) is None:
            return None
        path = PurePosixPath(os.path.normpath(directory))
        return next((c for c in self.checkouts if PurePosixPath(os.path.normpath(c.directory)) == path), None)


def _is_under(path: str, roots: tuple[str, ...]) -> bool:
    if not path.startswith("/"):
        return False
    place = PurePosixPath(os.path.normpath(path))
    return any(place == r or r in place.parents for r in (PurePosixPath(os.path.normpath(r)) for r in roots))


def make_host_repo_reader(
    checkouts: list[HostCheckout],
    roots: tuple[str, ...],
    home: str | None = None,
    real_roots: dict[str, str] | None = None,
) -> HostRepoReader:
    """real_roots maps a root to its real path on the host; only those of the roots given count."""
    kept = tuple(r for r in roots if r.startswith("/"))
    real = tuple(v for k, v in (real_roots or {}).items() if k in kept and v.startswith("/"))
    return HostRepoReader(tuple(checkouts), kept, home, real)


@dataclass(frozen=True)
class Target:
    key: str
    """A claim key, or a prefix ending in ':' that matches every branch of a repo (push --all)."""
    action: str
    pushed: tuple[str, str] | None = field(default=None, compare=False)
    """A git push's checkout and the local revision it sends there."""
    merged_before: tuple[str, ...] = field(default=(), compare=False)
    """The PRs below it in its stack that the same command merges, as lowercase owner/repo#N."""
    lands_on: str | None = field(default=None, compare=False)
    """The branch a stack merge brings it to; its own base may be the PR below it."""


@dataclass(frozen=True)
class Unreadable:
    text: str
    kind: str
    """PUSH, MERGE, STACK_MERGE or CLOSE it may be, or COMMAND: on a worker host, a command the guard cannot read."""
    refused_on_mac: bool = False
    """Its text hides which PR it merges or closes: a way around the owner's merge rule, refused on the Mac too."""


def map_command_to_targets(
    command: str,
    cwd: str,
    unreadable: list[Unreadable] | None = None,
    read_repo: RepoReader = read_repo_facts,
    strict: bool = False,
    home: str | None = None,
) -> list[Target]:
    """Resources a shell command would unambiguously mutate, from its text alone (no network, no git calls).

    Anything ambiguous yields no target: a wrong denial stalls an agent, a miss only loses a safety net.
    A push, merge or close it cannot read is added to unreadable, for checks that must fail closed instead.
    strict is for a worker host: once the command mentions a trigger, every part of it must be one the guard reads,
    else it is added as COMMAND. home is then the host's, for a ~ in a path; unknown, a ~ reads nothing.
    """
    # A quoted ~ is literal to the shell, yet the lexer drops the quotes: then no ~ is read.
    host_home = (home if home and not _QUOTED_TILDE_RE.search(command) else "~") if strict else None
    targets: list[Target] = []
    current_dir: str | None = cwd
    # A cd to a path the shell builds: its literal text is still read, but the target it gives is a guess.
    dir_hidden = False
    branch_override: str | None = None
    branch_sure = True
    conditional_state = False
    moved = False
    bodies: list[tuple[int, str]] = []
    prefixes: list[list[str]] = []
    expanding: list[tuple[int, str]] = []
    redirections: list[list[str]] = []
    substitutions: list[str] = []
    segments = segment_command(command, bodies, prefixes, expanding, redirections, substitutions)
    strict = (
        strict
        and _mentions_trigger(command)
        and _shows_guarded_command(command, segments, bodies, prefixes, expanding, redirections, substitutions)
    )
    found: list[Unreadable] = unreadable if unreadable is not None else []
    mentioned_as_data = False
    unknown_programs: list[list[str]] = []

    def note(kind: str, words: list[str], refused_on_mac: bool = False) -> None:
        found.append(Unreadable(" ".join(words), kind, refused_on_mac))

    if strict and not segments:
        # The lexer could not read it, yet the shell may run it.
        note(COMMAND, [command])
    for index, (tokens, joined_by) in enumerate(segments):
        env = [w for w in prefixes[index] if _ENV_ASSIGNMENT_RE.match(w)]
        body = "\n".join(text for owner, text in bodies if owner == index)
        if (joined_by in (";", "\n", "&") and conditional_state) or (joined_by == "||" and moved):
            # A cd/checkout that ran only if an earlier command succeeded (or failed) leaves later,
            # unconditional commands in an unknown directory; one run because a command failed may follow a cd that
            # failed, or one that did not.
            current_dir, dir_hidden, branch_override, branch_sure, conditional_state = None, False, None, True, False
        hidden_run = any(
            _substitutes(t)
            for t in (*prefixes[index], *redirections[index], *tokens, *(b for o, b in expanding if o == index))
        )
        if strict and hidden_run:
            note(COMMAND, [*prefixes[index], *tokens])
            continue
        if not tokens:
            if strict and any(REPO_ENV_RE.match(w) for w in env):
                note(COMMAND, env)
            continue
        if strict and (joined_by in ("(", ")") or tokens[0] in SHELL_KEYWORDS):
            note(COMMAND, tokens)
            continue
        # A host already refuses these as commands it cannot read.
        piped = segments[index - 1][0][1:] if joined_by in ("|", "|&") else []
        piped_bodies = [text for owner, text in bodies if owner == index - 1] if joined_by in ("|", "|&") else []
        # What a pipe's producer writes is unknown: its words, each and together, stand in for it.
        stdin = [body, *piped_bodies, " ".join(piped), *piped]
        if not strict and (_runs_hidden_push(tokens, stdin) or _is_unplain_push(tokens)):
            note(WRAPPED, tokens, refused_on_mac=True)
            continue
        if tokens[0] == "cd":
            next_join = segments[index + 1][1] if index + 1 < len(segments) else None
            # In a pipeline, in the background or behind a wrapper such as env, cd moves no directory of this shell.
            if (
                joined_by in ("|", "|&")
                or next_join in ("&", "|", "|&")
                or any(not _ENV_ASSIGNMENT_RE.match(w) for w in prefixes[index])
            ):
                if strict:
                    note(COMMAND, [*prefixes[index], *tokens])
                continue
            destination = tokens[1] if len(tokens) > 1 else "~"
            hidden = (
                _is_expanded(destination)
                or destination == "-"
                or (host_home is not None and _has_inner_parent(destination))
            )
            # A redirection the shell cannot open skips the cd, and the command after it runs where it was.
            if strict and (len(tokens) > 2 or hidden or env or redirections[index]):
                note(COMMAND, tokens)
            moved = True
            if joined_by == "||" or current_dir is None:
                current_dir, dir_hidden = None, False
            else:
                current_dir = _resolve(current_dir, destination, host_home)
                dir_hidden = hidden or (dir_hidden and not destination.startswith(("/", "~")))
                conditional_state = conditional_state or joined_by == "&&"
            branch_override, branch_sure = None, True
            continue
        if tokens[0] == "gh":
            tokens = _move_gh_repo_option_last(tokens)
        noted = len(found)
        if current_dir is None:
            kind = _classify(tokens)
            if kind is not None and (kind != COMMAND or strict):
                note(kind, tokens, refused_on_mac=kind == STACK_MERGE)
        elif (switched := _read_switched_branch(tokens)) is not None:
            branch, branch_sure = switched
            if branch is not None:
                branch_override = branch
                conditional_state = conditional_state or joined_by in ("&&", "||")
        else:
            branch_unknown = strict and not branch_sure
            if tokens[0] == "git":
                pushed, unsure = _git_targets(
                    tokens[1:], env, current_dir, read_repo, branch_override, branch_unknown, host_home
                )
                # A variable or substitution is expanded by the shell later; its literal text names no real branch.
                expanded = any(_is_expanded(t) for t in tokens)
                if _is_branch_change(tokens) and (not pushed or unsure or expanded or dir_hidden):
                    note(PUSH, tokens)
                targets.extend(pushed)
            elif tokens[0] == "gh" and tokens[1:2] == ["pr"] and tokens[2:3] in (["merge"], ["close"]):
                kind = MERGE if tokens[2] == "merge" else CLOSE
                named, unsure, rewritten = _gh_pr_targets(
                    tokens[2], tokens[3:], env, current_dir, read_repo, branch_override, branch_unknown, dir_hidden
                )
                if not named or unsure or (strict and rewritten):
                    note(kind, tokens, refused_on_mac=unsure and kind == MERGE)
                targets.extend(named)
                if kind == MERGE and _NO_MERGE_FLAGS.intersection(tokens[3:]):
                    targets.extend(Target(t.key, NO_MERGE) for t in named)
                if kind == CLOSE and any(a in ("-d", "--delete-branch") for a in tokens[3:]):
                    targets.extend(Target(t.key, "gh pr close --delete-branch") for t in named)
            elif _classify(tokens) == STACK_MERGE:
                # Without a number gh takes the stack its local state file has for the branch: unread, so refused.
                named, unsure, rewritten = _gh_pr_targets(
                    "merge", tokens[3:], env, current_dir, read_repo, branch_unknown=True, dir_hidden=dir_hidden,
                    value_options=_GH_STACK_MERGE_VALUE_OPTIONS, value_shorts=frozenset(),
                )  # fmt: skip
                stacks = [Target(t.key, STACK_MERGE) for t in named if t.key.startswith("pr:")]
                if not stacks or unsure or (strict and rewritten):
                    note(STACK_MERGE, tokens, refused_on_mac=True)
                else:
                    targets.extend(stacks)
            elif tokens[0] == "gh" and tokens[1:2] == ["pr"] and tokens[2:3] in (["ready"], ["edit"]):
                # Only a claim guards these: a PR it cannot name passes, and no merge rule applies.
                named, _, _ = _gh_pr_targets(
                    tokens[2], tokens[3:], env, current_dir, read_repo, branch_override, branch_unknown,
                    dir_hidden, _GH_PR_EDIT_VALUE_OPTIONS, _GH_PR_EDIT_VALUE_SHORTS,
                )  # fmt: skip
                targets.extend(named)
            elif tokens[0] == "gh" and tokens[1:2] == ["pr"] and tokens[2:3] == ["update-branch"]:
                named, unsure, rewritten = _gh_pr_targets(
                    "update-branch", tokens[3:], env, current_dir, read_repo, branch_override, branch_unknown,
                    dir_hidden,
                )  # fmt: skip
                if not named or unsure or (strict and rewritten):
                    note(PUSH, tokens)
                targets.extend(named)
            elif tokens[0] == "gh" and tokens[1:2] == ["api"]:
                named, kind, unsure = _gh_api_targets(tokens[2:])
                if kind in (MERGE, CLOSE) and (not named or unsure):
                    note(kind, tokens, refused_on_mac=True)
                elif kind == COMMAND and strict:
                    note(COMMAND, tokens)
                targets.extend(named)
        if strict and len(found) == noted:
            verdict = _read_strict_verdict(tokens, env, body, joined_by)
            if verdict == "unread":
                note(COMMAND, tokens)
            elif verdict == "data":
                mentioned_as_data = True
            elif verdict == "unknown":
                unknown_programs.append(tokens)
    if not strict:
        # A keyword may also hide a cd before the stack merge, which would then be looked up in another repo.
        in_keywords = any(tokens and tokens[0] in SHELL_KEYWORDS for tokens, _ in segments)
        if any(_runs_stack_merge(text) for text in ([command] if in_keywords else substitutions)):
            note(WRAPPED, [command], refused_on_mac=True)
            targets = [t for t in targets if t.action != STACK_MERGE]
    if strict and mentioned_as_data and unknown_programs:
        # The trigger's text sits in data (echo, a heredoc) that a program the guard does not know may run.
        note(COMMAND, unknown_programs[0])
    return targets


def _runs_stack_merge(text: str, depth: int = 0) -> bool:
    """Shell text runs a stack merge: plainly, after a keyword, in what it wraps or in a substitution."""
    substitutions: list[str] = []
    runs = [tokens for tokens, _ in segment_command(text, [], [], [], [], substitutions)]
    while runs:
        run = strip_prefixes(list(dropwhile(lambda word: word in SHELL_KEYWORDS, runs.pop())))
        if run and _classify(run) == STACK_MERGE:
            return True
        runs += list_wrapped_runs(run) if run else []
    return depth < _SHELL_TEXT_DEPTH and any(_runs_stack_merge(inner, depth + 1) for inner in substitutions)


# Shell text inside shell text, deeper than this, is not read: strict mode stays on.
_SHELL_TEXT_DEPTH = 4
_CODE_WORD_SPLIT_RE = re.compile(r"[\s'\"`$(){};&|<>\[\],]+")


def _shows_guarded_command(
    command: str,
    segments: list[tuple[list[str], str]],
    bodies: list[tuple[int, str]],
    prefixes: list[list[str]],
    expanding: list[tuple[int, str]],
    redirections: list[list[str]],
    substitutions: list[str],
    depth: int = 0,
) -> bool:
    """A push, merge or close written as a program and its words anywhere in the text, quoted strings and heredoc
    bodies included, or a program the shell builds; a trigger's words scattered through reads and prose are not one.
    What a substitution, a shell -c, eval or a heredoc fed to a shell runs is read as shell text too.
    """
    if ROBOT in command or not segments or depth > _SHELL_TEXT_DEPTH:
        return True
    if any(_shell_text_shows_guarded_command(text, depth + 1) for text in substitutions):
        return True
    for index, (tokens, _) in enumerate(segments):
        stdin = [body for owner, body in bodies if owner == index]
        if tokens and _tokens_show_guarded_command(tokens, depth, stdin, prefixes[index]):
            return True
        # The lexer keeps a substitution in a redirection's word or an expanded heredoc whole; its text is unread.
        unread = [*redirections[index], *(body for owner, body in expanding if owner == index)]
        if any(_substitutes(text) and _mentions_trigger(text) for text in unread):
            return True
        if _names_guarded_command([piece for text in redirections[index] for piece in text.split()]):
            return True
    return any(_names_guarded_command(body.split()) for _, body in bodies)


def _shell_text_shows_guarded_command(text: str, depth: int) -> bool:
    bodies: list[tuple[int, str]] = []
    prefixes: list[list[str]] = []
    expanding: list[tuple[int, str]] = []
    redirections: list[list[str]] = []
    substitutions: list[str] = []
    segments = segment_command(text, bodies, prefixes, expanding, redirections, substitutions)
    return _shows_guarded_command(text, segments, bodies, prefixes, expanding, redirections, substitutions, depth)


def _tokens_show_guarded_command(
    tokens: list[str], depth: int, stdin: Sequence[str] = (), prefix: Sequence[str] = ()
) -> bool:
    """One simple command: a program the shell builds, a guarded command in its words or its dropped prefix words,
    or one in what it wraps (list_wrapped_runs); a script it runs, such as a shell -c string, is read as shell text."""
    if _names_guarded_command([piece for word in (*prefix, *tokens) for piece in word.split()]):
        return True
    # After these a command starts; after case, for or select a word or a name does.
    while tokens:
        if tokens[0] in ("{", "!", "if", "then", "else", "elif", "while", "until", "do"):
            tokens = tokens[1:]
        elif tokens[0] == "function":
            tokens = tokens[2:]
        elif tokens[0] == "time":
            tokens = list(dropwhile(lambda word: word.startswith("-"), tokens[1:]))
        else:
            break
    tokens = strip_prefixes(tokens)
    if not tokens:
        return False
    if "$" in tokens[0] or "`" in tokens[0]:
        return True
    scripts: list[str] = []
    runs = list_wrapped_runs(tokens, stdin, scripts)
    return any(_shell_text_shows_guarded_command(script, depth + 1) for script in scripts) or any(
        _tokens_show_guarded_command(run, depth + 1) for run in runs
    )


def _names_guarded_command(words: list[str]) -> bool:
    """git followed by push; gh followed by pr and merge, close or update-branch, by stack merge, or by an api call
    that may merge, close or write a branch; or git or gh followed by a subcommand the shell fills in. Code such as
    os.system('git push') counts: each word is also split at quotes, brackets and shell signs."""
    pieces: list[tuple[int, str]] = []
    for n, word in enumerate(words):
        split = [piece for piece in _CODE_WORD_SPLIT_RE.split(word) if piece]
        # The lexer leaves an unquoted $( as a lone "$" word; it still stands where the shell puts its output.
        pieces += [(n, piece) for piece in split] or ([(n, word)] if _is_expanded(word) else [])
    for i, (_, piece) in enumerate(pieces):
        name = PurePosixPath(piece).name
        # git-push is how git runs its own subcommands, and it may be called by that name.
        if name == "git-push":
            return True
        if name not in ("git", "gh"):
            continue
        rest = pieces[i + 1 :]
        # gh's -R and --repo take a value, like git's -C and -c.
        value_options = GIT_VALUE_OPTIONS if name == "git" else ("-R", "--repo")
        j = 0
        while j < len(rest) and rest[j][1].startswith("-"):
            j += 2 if rest[j][1] in value_options else 1
        if j < len(rest) and _is_expanded(words[rest[j][0]]):
            return True
        if name == "gh" and j < len(rest) and rest[j][1] in ("pr", "stack"):
            k = j + 1
            while k < len(rest) and rest[k][1].startswith("-"):
                k += 2 if rest[k][1] in value_options else 1
            # Prose such as "`gh pr list` order" ends the word in a backtick; a filled-in action starts with one.
            if k < len(rest) and words[rest[k][0]].lstrip("'\"").startswith(("$", "`")):
                return True
            action = [p for _, p in rest[k : k + 2]]
            if rest[j][1] == "stack" and action[:1] == ["merge"] and action[1:] not in (["--help"], ["-h"]):
                return True
        later = [p for _, p in rest]
        # git -c alias.p=push p runs a push.
        if name == "git" and ("push" in later or any(p.lower().startswith("alias.") for p in later)):
            return True
        if name == "gh" and "pr" in later and {"merge", "close", "update-branch"} & set(later[later.index("pr") :]):
            return True
        if name == "gh" and "api" in later:
            # Read as shell words and as code words: os.system('gh api -X PUT .../merge') keeps its quote on the path.
            for args in (words[rest[later.index("api")][0] + 1 :], later[later.index("api") + 1 :]):
                _, kind, _ = _gh_api_targets(args)
                if kind is not None or any("graphql" in w for w in args):
                    return True
    return False


def _mentions_trigger(text: str) -> bool:
    """A trigger, or the robot that the gate also sends to the guard for its title check."""
    return ROBOT in text or matches_trigger(text)


def matches_trigger(text: str) -> bool:
    """The shell gate's test, also on the text the shell runs once quotes and line continuations are gone."""
    plain = _QUOTING_RE.sub("", text.replace("\\\n", ""))
    globs = [convert_trigger_to_glob(t) for t in DEFAULT_TRIGGERS]
    return any(fnmatch.fnmatchcase(variant, glob) for glob in globs for variant in (text, plain))


def convert_trigger_to_glob(trigger: str) -> str:
    """An unquoted case pattern: `*` stays a wildcard, spaces match any run of characters."""
    if not re.fullmatch(r"[A-Za-z0-9 *_./-]+", trigger):
        raise ValueError(f"guard trigger {trigger!r} may only use letters, digits, spaces and * _ . / -")
    return "*" + "*".join(trigger.split()) + "*"


def _read_strict_verdict(tokens: list[str], env: list[str], body: str, joined_by: str) -> str | None:
    """None: read. data: an inert program whose text mentions a trigger. unknown: a program the guard does not know,
    fine unless the command's data mentions a trigger. unread: never fine in a command that mentions one."""
    head = tokens[0]
    if head in ("git", "gh"):
        if not all(_HARMLESS_ENV_RE.match(w) for w in env):
            return "unread"
        return None if (_git_is_read(tokens[1:]) if head == "git" else _gh_is_read(tokens[1:])) else "unread"
    if any(REPO_ENV_RE.match(w) for w in (*env, *tokens)):
        return "unread"
    mentions = _mentions_trigger(" ".join([*env, *tokens, body]))
    if head in _INERT_COMMANDS:
        return "data" if mentions else None
    return "unread" if mentions or joined_by in ("|", "|&") else "unknown"


def _git_is_read(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg in ("-C", "-c") and i + 1 < len(args) and not _is_expanded(args[i + 1]):
            if arg == "-c" and not _is_harmless_config(args[i + 1]):
                return False
            i += 2
        elif (arg.startswith("-C") and len(arg) > 2 and not _is_expanded(arg)) or arg in _GIT_PLAIN_GLOBALS:
            i += 1
        else:
            return False
    if i >= len(args):
        return True
    sub, rest = args[i], args[i + 1 :]
    shorts = _GIT_RUNNING_SHORTS.get(sub, "")
    for arg in rest:
        if arg == "--":
            break
        name = arg.split("=", 1)[0]
        if arg.startswith("--") and len(name) > 3 and any(option.startswith(name) for option in _GIT_RUNNING_OPTIONS):
            return False
        if sub == "clone" and name == "--config":
            return False
        if not arg.startswith("--") and arg.startswith("-") and any(letter in arg[1:] for letter in shorts):
            return False
    return sub in _GIT_READ_SUBCOMMANDS


def _gh_is_read(args: list[str]) -> bool:
    if not args:
        return True
    if args[0] == "pr":
        return len(args) < 2 or args[1] in _GH_PR_INERT
    if args[0] == "repo":
        return len(args) < 2 or args[1] in _GH_REPO_INERT
    if args[0] == "stack":
        return len(args) < 2 or args[1] in _GH_STACK_INERT
    return args[0] in _GH_INERT_GROUPS


def _substitutes(word: str) -> bool:
    """Command or process substitution: the shell runs a command hidden inside the word."""
    return "$(" in word or "`" in word or "<(" in word or ">(" in word


def _is_expanded(word: str) -> bool:
    return "$" in word or "`" in word or bool(_BRACE_EXPANSION_RE.search(word))


def list_wrapped_runs(
    tokens: list[str], stdin: Sequence[str] = (), scripts_out: list[str] | None = None
) -> list[list[str]]:
    """The commands a shell -c or -s, eval, xargs, sudo, find -exec, script or env -S runs.

    stdin is the text fed to the command by a heredoc or a pipe, which a shell runs as its script. scripts_out gets
    the text of each script, before it is cut into commands.
    """
    head, words = PurePosixPath(tokens[0]).name, tokens[1:]
    runs: list[list[str]] = []
    scripts: list[str] = []
    if value_option := _COMMAND_RUNNERS.get(head):
        while words and words[0].startswith("-"):
            words = words[2:] if value_option.fullmatch(words[0]) else words[1:]
        # sudo -s or -i with no command runs a shell, which reads its input.
        runs.append(words if words and not words[0].startswith("<") else ["sh", *words])
    elif head == "find":
        runs += [words[k + 1 :] for k, word in enumerate(words) if word in _FIND_EXECS]
    elif head == "eval":
        scripts.append(" ".join(words))
    elif head == "script":
        # Linux runs -c's string; macOS runs the words after the log file.
        while words and words[0].startswith("-"):
            if words[0] in ("-c", "--command") and len(words) > 1:
                scripts.append(words[1])
            words = words[2:] if words[0] in _SCRIPT_VALUE_OPTIONS else words[1:]
        runs += [words[1:]] if len(words) > 1 else []
    elif head in SHELLS:
        scripts += [script for flag, script in pairwise(words) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag)]
        here_strings = [w.removeprefix("<<<") or after for w, after in pairwise([*words, ""]) if w.startswith("<<<")]
        scripts += [*stdin, *here_strings]
    else:
        # env's options, with env already stripped; -S splits a string into the command.
        for k, word in enumerate(tokens[: next((k for k, w in enumerate(tokens) if not w.startswith("-")), None)]):
            if split := _ENV_SPLIT_RE.fullmatch(word):
                scripts.append(split.group(1) or (tokens[k + 1] if k + 1 < len(tokens) else ""))
    if scripts_out is not None:
        scripts_out += scripts
    return [*runs, *(segment for script in scripts for segment, _ in segment_command(script))]


def _runs_hidden_push(tokens: list[str], stdin: Sequence[str] = ()) -> bool:
    """A wrapped command (list_wrapped_runs) that pushes or merges in a way the guard judges."""
    head = PurePosixPath(tokens[0]).name
    # A shell with no -c reads its input as its script, so the commands in it do not get that input again.
    reads_stdin_as_script = head in SHELLS and not any(
        re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", word) for word in tokens[1:]
    )
    for run in list_wrapped_runs(tokens, stdin):
        while run and run[0] in SHELL_KEYWORDS:
            run = run[1:]
        run = strip_prefixes(run)
        run = [PurePosixPath(run[0]).name, *run[1:]] if run else run
        if run and (
            _classify(_move_gh_repo_option_last(run) if run[0] == "gh" else run)
            # xargs reads its input as arguments; what it runs gets none.
            or _runs_hidden_push(run, () if head == "xargs" or reads_stdin_as_script else stdin)
        ):
            return True
    return False


def script_runs_push(script: str, depth: int = 0) -> bool:
    """A shell script's text pushes, merges or closes. Each command is read as _runs_hidden_push reads a wrapped one,
    the whole text as the guard reads a command, and each $( ) in quotes as a script of its own. The script's repo is
    on another machine, so every push, merge or close counts, whatever it targets."""
    bodies: list[tuple[int, str]] = []
    substitutions: list[str] = []
    for index, (tokens, _) in enumerate(segment_command(script, bodies, substitutions=substitutions)):
        run = strip_prefixes(list(dropwhile(lambda word: word in SHELL_KEYWORDS, tokens)))
        if not run:
            continue
        run = [PurePosixPath(run[0]).name, *run[1:]]
        stdin = [body for owner, body in bodies if owner == index]
        if _classify(_move_gh_repo_option_last(run) if run[0] == "gh" else run) or _runs_hidden_push(run, stdin):
            return True
    unreadable: list[Unreadable] = []
    targets = map_command_to_targets(script, "/", unreadable, read_repo=lambda _: None)
    branch_or_pr_write_actions = (
        "git push",
        "gh pr merge",
        "gh pr close",
        "gh pr update-branch",
        "gh api branch write",
    )
    if any(t.action.startswith(branch_or_pr_write_actions) for t in targets) or any(
        u.kind != COMMAND for u in unreadable
    ):
        return True
    return depth < 3 and any(script_runs_push(inner, depth + 1) for inner in substitutions)


def _is_unplain_push(tokens: list[str]) -> bool:
    """A git push behind a -c setting not known to be harmless, or to a url instead of a remote name."""
    if not _is_branch_change(tokens):
        return False
    args = tokens[1:]
    i = 0
    while args[i].startswith("-"):
        if args[i].startswith(("-c", "--config-env")) and not (args[i] == "-c" and _is_harmless_config(args[i + 1])):
            return True
        i += 2 if args[i] in GIT_VALUE_OPTIONS else 1
    push = _parse_push_args(args[i + 1 :])
    remote = push.positional[0] if push.positional else push.repo
    return remote is not None and bool(_URL_RE.match(remote))


def _is_harmless_config(setting: str) -> bool:
    return setting.partition("=")[0].lower().startswith(_HARMLESS_CONFIG)


def _classify(tokens: list[str]) -> str | None:
    """What a command may do to a branch or PR, when where it runs is unknown; gh's -R already moved last."""
    if tokens[:1] == ["gh"]:
        if tokens[1:2] == ["pr"] and tokens[2:3] in (["merge"], ["close"]):
            return MERGE if tokens[2] == "merge" else CLOSE
        if tokens[1:2] == ["pr"] and tokens[2:3] == ["update-branch"]:
            return PUSH
        if tokens[1:3] == ["stack", "merge"]:
            return None if {"-h", "--help"}.intersection(tokens[3:]) else STACK_MERGE
        if tokens[1:2] == ["api"]:
            return _gh_api_targets(tokens[2:])[1]
        return None
    return PUSH if _is_branch_change(tokens) else None


def map_stack_targets_to_pr_targets(targets: list[Target], deadline: float) -> tuple[list[Target], str | None]:
    """Each stack merge as one `gh pr merge` per open PR it merges, bottom up, read from GitHub; or why a stack could
    not be read, to refuse the command with."""
    from bridge.review_github import GitHubError, fetch_stack_merge

    mapped: list[Target] = []
    for target in targets:
        if target.action != STACK_MERGE:
            mapped.append(target)
            continue
        repo, _, number = target.key.removeprefix("pr:").partition("#")
        try:
            base, numbers = fetch_stack_merge(repo, int(number), deadline)
        except GitHubError as exc:
            return [], (
                f"bridge: which PRs `gh stack merge {number}` would merge in {repo} could not be read from GitHub "
                f"({exc}), so none of them could be checked. Check that {number} is a stack or a stacked PR of that "
                "repository, and retry once GitHub answers."
            )
        refs = [f"{repo}#{n}" for n in numbers]
        mapped += [
            Target(f"pr:{ref}", "gh pr merge", merged_before=tuple(refs[:below]), lands_on=base)
            for below, ref in enumerate(refs)
        ]
    return mapped, None


def add_merge_base_targets(conn: sqlite3.Connection, targets: list[Target]) -> list[Target]:
    """Merging a PR also changes its base branch; the base comes from cached PR state (no network here)."""
    extra: list[Target] = []
    for target in targets:
        if target.action != "gh pr merge":
            continue
        if target.lands_on is not None:
            repo = target.key.removeprefix("pr:").split("#")[0]
            extra.append(Target(f"branch:{repo}:{target.lands_on}", "gh pr merge (base branch)"))
        if target.key.startswith("pr:"):
            row = conn.execute("SELECT data FROM enrichment WHERE lower(ref) = ?", (target.key.lower(),)).fetchone()
            rows = [row] if row else []
            repo = target.key.removeprefix("pr:").split("#")[0]
        else:
            # Merging by branch name: find the cached open PR whose head is that branch.
            repo, _, head = target.key.removeprefix("branch:").partition(":")
            rows = [
                r
                for r in conn.execute(
                    "SELECT data FROM enrichment WHERE ref LIKE ? AND data IS NOT NULL", (f"pr:{repo}#%",)
                )
                if json.loads(r["data"]).get("head") == head and json.loads(r["data"]).get("state") == "OPEN"
            ]
        for row in rows:
            base = json.loads(row["data"]).get("base") if row["data"] else None
            if isinstance(base, str) and base:
                extra.append(Target(f"branch:{repo}:{base}", "gh pr merge (base branch)"))
    return targets + extra


def find_conflicts(conn: sqlite3.Connection, targets: list[Target], conversation_id: str | None) -> list[Holder]:
    """Claims on the targets held by another conversation that still has a live session."""
    conflicts: dict[str, Holder] = {}
    for target in targets:
        if target.key.endswith(":"):
            where, args = "c.resource LIKE ? OR c.alias LIKE ?", [target.key + "%", target.key + "%"]
        else:
            where, args = "c.resource = ? OR c.alias = ?", [target.key, target.key]
        rows = conn.execute(
            f"""
            SELECT c.*, EXISTS (
                SELECT 1 FROM instances i WHERE i.conversation_id = c.holder_conversation AND i.ended_at IS NULL
            ) AS live
            FROM claims c WHERE ({where})
            """,
            args,
        ).fetchall()
        for row in rows:
            holder = map_row_to_holder(row)
            if holder.holder_conversation != conversation_id and _holder_is_running(conn, holder):
                conflicts[holder.resource] = holder
    return list(conflicts.values())


def _read_switched_branch(tokens: list[str]) -> tuple[str | None, bool] | None:
    """None for a command that is no checkout or switch; else the branch it may leave checked out, and whether that is
    certain: `git checkout x` may restore a file x instead, and a form not read leaves the branch unknown."""
    if tokens[:1] != ["git"]:
        return None
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        i += 2 if tokens[i] in GIT_VALUE_OPTIONS else 1
    if i >= len(tokens) or tokens[i] not in ("checkout", "switch"):
        return None
    if i > 1:
        # -C, --git-dir and the like may switch another checkout, or this one.
        return None, False
    rest = tokens[2:]
    created = bool(rest) and rest[0] in ("-c", "-C", "-b", "-B", "--create", "--force-create")
    if rest and (created or rest[0] == "--"):
        rest = rest[1:]
    if not rest or rest[0].startswith("-"):
        return None, False
    return rest[0], (created or tokens[1] == "switch") and not _is_expanded(rest[0])


def _move_gh_repo_option_last(tokens: list[str]) -> list[str]:
    """gh takes -R anywhere, even before `pr merge`; the recognizers expect the verb right after gh. Another option's
    value is kept as it is, however much it looks like -R."""
    kept: list[str] = []
    repo: list[str] = []
    i = 0
    while i < len(tokens):
        arg = tokens[i]
        name, eq, _ = arg.partition("=")
        if name == "--repo":
            repo = ["--repo", arg.split("=", 1)[1] if eq else (tokens[i + 1] if i + 1 < len(tokens) else "")]
            i += 1 if eq else 2
            continue
        if arg.startswith("--"):
            kept.append(arg)
            if not eq and (name in _GH_MERGE_VALUE_OPTIONS or name in _GH_API_VALUE_LONGS) and i + 1 < len(tokens):
                kept.append(tokens[i + 1])
                i += 1
            i += 1
            continue
        letter, value = read_short_cluster(arg, _GH_VALUE_SHORTS)
        if letter is None:
            kept.append(arg)
            i += 1
            continue
        taken = value is None and i + 1 < len(tokens)
        if value is None:
            value = tokens[i + 1] if taken else ""
        if letter == "R":
            # A cluster such as -dR keeps its other letters.
            rest = arg[1 : arg.index("R")]
            kept.extend([f"-{rest}"] if rest else [])
            repo = ["--repo", value]
        else:
            kept.extend([arg, tokens[i + 1]] if taken else [arg])
        i += 2 if taken else 1
    return kept + repo


def read_short_cluster(arg: str, value_letters: frozenset[str]) -> tuple[str | None, str | None]:
    """A pflag cluster such as -iXPUT or -f=x: its first letter that takes a value, and that value when it is inside
    the word (None: it is the next word). (None, None) for a word with no such letter."""
    if not arg.startswith("-") or arg.startswith("--") or len(arg) < 2:
        return None, None
    for j, letter in enumerate(arg[1:], 1):
        if letter in value_letters:
            value = arg[j + 1 :]
            return letter, (value.removeprefix("=") if value else None)
    return None, None


def _is_branch_change(tokens: list[str]) -> bool:
    """A git push that may update a branch; a dry run or a tags-only push cannot."""
    if tokens[:1] != ["git"]:
        return False
    args = tokens[1:]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_VALUE_OPTIONS else 1
    if i >= len(args) or args[i] != "push":
        return False
    push = _parse_push_args(args[i + 1 :])
    if push.dry:
        return False
    refspecs = push.positional[1:]
    if refspecs and all(r.rpartition(":")[2].lstrip("+").startswith("refs/tags/") for r in refspecs):
        return False
    return not (push.tags and not refspecs)


@dataclass(frozen=True)
class _PushArgs:
    positional: list[str]
    repo: str | None = None
    everything: bool = False
    dry: bool = False
    delete: bool = False
    tags: bool = False
    prune: bool = False
    unsure: bool = False
    """An option the guard does not read, or one that runs another program or pushes submodules too."""


def _parse_push_args(args: list[str]) -> _PushArgs:
    positional: list[str] = []
    flags: set[str] = set()
    repo: str | None = None
    unsure = False
    i = 0
    while i < len(args):
        arg = args[i]
        name, eq, value = arg.partition("=")
        if arg == "--":
            positional.extend(args[i + 1 :])
            break
        if not arg.startswith("-") or arg == "-":
            positional.append(arg)
        elif name in ("--push-option", "--repo", "--receive-pack", "--exec", "--recurse-submodules"):
            if not eq:
                value = args[i + 1] if i + 1 < len(args) else ""
                i += 1
            if name == "--repo":
                # Read for the Mac's claim check; a host refuses it as asked of a push it cannot fully read.
                repo, unsure = value, True
            elif name != "--push-option" and not (name == "--recurse-submodules" and value in ("check", "no")):
                unsure = True
        elif name in ("--all", "--branches", "--mirror"):
            flags.add("everything")
        elif name in ("--dry-run", "--delete", "--tags", "--prune"):
            flags.add(name.removeprefix("--").removesuffix("-run"))
        elif name in _PUSH_FLAGS:
            pass
        elif arg.startswith("--"):
            unsure = True
        else:
            for j, letter in enumerate(arg[1:], 1):
                if letter == "o":
                    if j == len(arg) - 1:
                        i += 1
                    break
                if letter in "nd":
                    flags.add({"n": "dry", "d": "delete"}[letter])
                elif letter not in "fuqv46":
                    unsure = True
        i += 1
    return _PushArgs(
        positional, repo, "everything" in flags, "dry" in flags, "delete" in flags, "tags" in flags,
        "prune" in flags, unsure,
    )  # fmt: skip


def sync_claims_flag(conn: sqlite3.Connection) -> None:
    """The PreToolUse shell guard skips Python entirely unless this file exists: a claim, or a PR the owner's rule
    keeps from merging."""
    if conn.in_transaction:
        _write_claims_flag(conn)
        return
    # The write lock orders this against a start or stop, so a stale "nothing open" cannot delete a fresh flag.
    with transaction(conn):
        _write_claims_flag(conn)


def _write_claims_flag(conn: sqlite3.Connection) -> None:
    flag = claims_flag_path()
    # Any queued PR keeps the flag: a ready PR's merge must still reach the guard once the queue goes stale.
    blocked = conn.execute(
        "SELECT 1 FROM review_prs WHERE closed_at IS NULL OR handed_over_at IS NOT NULL LIMIT 1"
    ).fetchone()
    if blocked or conn.execute("SELECT 1 FROM claims LIMIT 1").fetchone():
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    else:
        flag.unlink(missing_ok=True)


def claims_flag_path() -> Path:
    return state_dir() / "claims-active"


def _holder_is_running(conn: sqlite3.Connection, holder: Holder) -> bool:
    """Checks the holder's processes directly, so a crash the registry has not noticed yet cannot block anyone."""
    rows = conn.execute(
        "SELECT pid, proc_start_ms FROM instances WHERE conversation_id = ? AND ended_at IS NULL",
        (holder.holder_conversation,),
    ).fetchall()
    for row in rows:
        start = process_start_ms(int(row["pid"]))
        if start is not None and abs(start - int(row["proc_start_ms"])) <= PROC_START_TOLERANCE_MS:
            return True
    return False


def _git_targets(
    args: list[str],
    env: list[str],
    cwd: str,
    read_repo: RepoReader,
    branch_override: str | None = None,
    branch_unknown: bool = False,
    home: str | None = None,
) -> tuple[list[Target], bool]:
    """The branches a git push updates, and whether config, options or environment the guard does not read may send it
    elsewhere: the Mac still checks those targets, a worker host refuses the push."""
    directory = cwd
    unsure = any(REPO_ENV_RE.match(w) for w in env)
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg == "-c" and i + 1 < len(args) and _is_harmless_config(args[i + 1]):
            pass
        elif arg.startswith("-c") or arg.startswith("--config-env"):
            # Inline config can redirect the push; give up rather than guess.
            return [], True
        elif arg == "-C" and i + 1 < len(args):
            directory = _resolve(directory, args[i + 1], home)
            unsure = unsure or _is_expanded(args[i + 1]) or (home is not None and _has_inner_parent(args[i + 1]))
        elif arg.startswith("-C"):
            directory = _resolve(directory, arg[2:], home)
            # The shell expands no ~ inside -C~/x.
            host_unsure = home is not None and (_has_inner_parent(arg[2:]) or arg[2:].startswith("~"))
            unsure = unsure or _is_expanded(arg) or host_unsure
        elif arg.split("=", 1)[0] in _GIT_REPO_OPTIONS:
            unsure = True
        i += 2 if arg in GIT_VALUE_OPTIONS else 1
    if i >= len(args) or args[i] != "push":
        return [], False
    git = read_repo(directory)
    if git is None:
        return [], True
    push = _parse_push_args(args[i + 1 :])
    refspecs = push.positional[1:]
    # --tags alone pushes only tags; beside a refspec, the refspec's branch is still pushed. --prune leaves which
    # branches are pushed as it was, and may also delete remote branches the guard cannot name.
    if push.dry or (push.tags and not refspecs):
        return [], unsure or push.unsure
    unsure = unsure or push.prune
    # pushDefault, pushRemote and push refspecs only steer a push that leaves out the remote or the refspec.
    unsure = unsure or push.unsure or git.custom_remote or (git.custom_push and not refspecs)
    current_branch = None if branch_unknown else branch_override or git.branch
    # A bare push goes where the branch tracks, which is not always origin.
    tracked = git.tracking.get(current_branch) if current_branch else None
    remote = push.positional[0] if push.positional else push.repo or tracked or "origin"
    repo = git.remotes.get(remote)
    if repo is None:
        # An explicit URL or a remote we cannot read: never substitute origin for it.
        return [], True
    repo = repo.lower()
    if push.delete:
        # A deleted branch is changed as much as a pushed one: its claim holds it too.
        names = [r.removeprefix("refs/heads/") for r in refspecs]
        if not names or any(not n or ":" in n or "*" in n or n == "HEAD" or n.startswith("refs/") for n in names):
            return [], True
        return [Target(f"branch:{repo}:{n}", "git push --delete") for n in names], unsure
    if push.everything:
        return [Target(f"branch:{repo}:", "git push --all")], unsure
    if not refspecs and git.push_default not in ("simple", "current", None):
        return [], True
    if not refspecs:
        if not current_branch:
            return [], unsure
        return [Target(f"branch:{repo}:{current_branch}", "git push", (directory, current_branch))], unsure
    targets: list[Target] = []
    for refspec in refspecs:
        if "*" in refspec or refspec.startswith(":"):
            return [], True
        source = refspec.lstrip("+").split(":")[0]
        destination = refspec.lstrip("+").split(":")[-1].removeprefix("refs/heads/")
        if destination == "HEAD":
            destination = current_branch or ""
        if destination.startswith("refs/") or not destination:
            return [], True
        if source == "HEAD" and current_branch:
            source = current_branch
        targets.append(Target(f"branch:{repo}:{destination}", "git push", (directory, source)))
    return targets, unsure


def _gh_api_targets(args: list[str]) -> tuple[list[Target], str | None, bool]:
    """The PR a `gh api` call merges or closes; what it may do (MERGE, CLOSE, COMMAND for a branch write or a query
    the guard cannot read, None for nothing guarded); and whether the PR is unknown though it may be changed."""
    method, fields, path, has_input = parse_gh_api_args(args)
    if path == "graphql" or path.endswith("/graphql"):
        field = next(((typed, v.split("=", 1)[1]) for typed, v in fields if v.startswith("query=")), None)
        if has_input or field is None or field[1].startswith("$") or (field[0] and field[1].startswith("@")):
            return [], COMMAND, True
        query = field[1]
        if _GRAPHQL_MUTATION_RE.search(query):
            if re.search(r"merge|enqueue", query, re.IGNORECASE):
                return [], MERGE, True
            if re.search(r"close", query, re.IGNORECASE) or _GRAPHQL_STATE_UPDATE_RE.search(query):
                return [], CLOSE, True
            if _GRAPHQL_BRANCH_WRITE_RE.search(query):
                return [], COMMAND, True
        return [], None, False
    if method in ("GET", "HEAD"):
        return [], None, False
    if match := _API_PULL_RE.search(path):
        owner, name, group, number, suffix = match.groups()
        known = number.isdigit() and not any(c in f"{owner}/{name}" for c in "{}$`")
        pr = f"pr:{owner.lower()}/{name.lower()}#{number}"
        suffix = (suffix or "").rstrip("/")
        if group == "pulls" and suffix in ("/merge", "/merge-async"):
            return ([Target(pr, "gh pr merge")] if known and method == "PUT" else []), MERGE, not known
        if not suffix:
            states = [v for _, v in fields if v.startswith("state=")]
            if has_input or any(v != "state=open" for v in states):
                return ([Target(pr, "gh pr close")] if known else []), CLOSE, not known
            return [], None, False
        if group == "pulls" and suffix == "/update-branch":
            return ([Target(pr, "gh pr update-branch")] if known else []), COMMAND, True
        return [], None, False
    if method == "PUT" and re.search(r"/pulls/[^/\s]+/merge(?:-async)?/?$", path):
        return [], MERGE, True
    if _API_BRANCH_WRITE_RE.search(path):
        return _map_api_branch_write_to_targets(path, fields, has_input), COMMAND, True
    if not path or _is_expanded(path):
        return [], COMMAND, True
    return [], None, False


def _map_api_branch_write_to_targets(path: str, fields: list[tuple[bool, str]], has_input: bool) -> list[Target]:
    """The branch a REST write names plainly: a merge into its base, a ref update, a file written on its branch. A
    branch it names in a body or a variable, or none (a file on the default branch), gives no target."""
    match = _API_BRANCH_PATH_RE.search(path)
    if match is None or _is_expanded(path):
        return []
    owner, name, kind, rest = match.groups()
    named = {} if has_input else dict(v.split("=", 1) for _, v in fields if "=" in v)
    rest = (rest or "").split("?")[0].strip("/")
    if kind == "merges":
        branch = named.get("base")
    elif kind == "contents":
        branch = named.get("branch")
    else:
        branch = rest.removeprefix("heads/") if rest.startswith("heads/") else None
    if not branch or _is_expanded(branch) or branch.startswith("@"):
        return []
    return [Target(f"branch:{owner.lower()}/{name.lower()}:{branch}", "gh api branch write")]


def parse_gh_api_args(args: list[str]) -> tuple[str, list[tuple[bool, str]], str, bool]:
    """Method, fields (typed for -F, whose @file is read from disk), path, and whether a body comes from --input."""
    method: str | None = None
    fields: list[tuple[bool, str]] = []
    positional: list[str] = []
    has_input = False
    i = 0
    while i < len(args):
        arg = args[i]
        option, value = "", ""
        if arg.startswith("--"):
            name, eq, value = arg.partition("=")
            if name in _GH_API_VALUE_LONGS:
                option = name
                if not eq:
                    value = args[i + 1] if i + 1 < len(args) else ""
                    i += 1
        elif arg.startswith("-") and len(arg) > 1:
            letter, attached = read_short_cluster(arg, _GH_API_VALUE_SHORTS)
            if letter is not None:
                option = "-" + letter
                value = attached if attached is not None else (args[i + 1] if i + 1 < len(args) else "")
                i += 1 if attached is None else 0
        else:
            positional.append(arg)
        if option in ("-X", "--method"):
            method = value.upper()
        elif option in ("-f", "--raw-field", "-F", "--field"):
            fields.append((option in ("-F", "--field"), value))
        elif option == "--input":
            has_input = True
        i += 1
    path = positional[0] if positional else ""
    return method or ("POST" if fields or has_input else "GET"), fields, path, has_input


@dataclass(frozen=True)
class MergeFacts:
    draft: bool
    approved: bool
    """A colleague's standing approval or the review bot's."""
    checks: str | None
    """The head commit's CI rollup; None when it has no CI at all."""
    merge_state: str | None
    merge_block: str | None
    """The owner's open comments, as the review queue last read them."""
    held: bool = False
    """Its lead holds it for the owner's own review."""
    owner_reviewed: bool = False
    """The owner pressed Publish or recorded a decision: no approval by a colleague or the bot stands in for it."""
    waits_on: str | None = None
    """Why a PR it merges after keeps it from merging: see find_dependency_wait."""
    colleague_block: str | None = None
    """A colleague's comments our side has not answered: see map_logins_to_colleague_block."""
    slack_question: str | None = None
    """The owner asked a colleague a question in the review post and no one has answered in its thread."""
    merge_setting: str = AUTONOMY_DEFAULTS["merge"]
    """The repo's autonomy merge setting: "alone" needs no owner's review."""


@dataclass(frozen=True)
class MergeRefusal:
    ref: str
    waits: tuple[str, ...]
    merge_block: str | None
    error: str | None = None
    held_why: str | None = None
    backport: str | None = None
    """The backport check's verdict: why it needs no approval, or why it still does."""
    ci_blocked_by: str | None = None
    """Why CI is red when GitHub itself refused to run it at the head, e.g. its billing."""
    waits_on: str | None = None
    colleague_block: str | None = None
    slack_question: str | None = None


def list_merge_waits(facts: MergeFacts) -> tuple[str, ...]:
    """What keeps a PR from merging under the owner's rule; empty: its lead may merge it. A head commit with no CI at
    all counts as green, as on repos without PR checks."""
    waits: list[str] = []
    if facts.held:
        waits.append(HELD)
    if facts.draft:
        waits.append(DRAFT)
    if facts.merge_block:
        waits.append(OWNER_COMMENTS_OPEN)
    if facts.colleague_block:
        waits.append(COLLEAGUE_COMMENTS_OPEN)
    if facts.slack_question:
        waits.append(SLACK_QUESTION_OPEN)
    if facts.waits_on:
        waits.append(WAITS_ON_PR)
    if not facts.owner_reviewed and facts.merge_setting != "alone":
        waits.append(NOT_OWNER_REVIEWED)
    if not facts.approved:
        waits.append(NOT_APPROVED)
    if facts.checks in _CI_RED_STATES:
        waits.append(CI_RED)
    elif facts.checks not in (None, "SUCCESS"):
        waits.append(CI_PENDING)
    if facts.merge_state == "DIRTY":
        waits.append(CONFLICTS)
    # GitHub recomputes mergeability after a push to the base or head and says UNKNOWN until it has.
    if facts.merge_state == "UNKNOWN":
        waits.append(CONFLICTS_UNKNOWN)
    # Branch protection can want more than the rule does, such as a person's approval where the review bot's does not
    # count: GitHub would refuse the merge.
    if facts.merge_state == "BLOCKED":
        waits.append(BLOCKED_ON_GITHUB)
    return tuple(waits)


def has_merge_ok_at_head(row: sqlite3.Row) -> bool:
    """The owner pressed Merge for this head: their word on it, never an approval."""
    return row["merge_ok_oid"] is not None and row["merge_ok_oid"] == row["head_oid"]


def has_force_approval(row: sqlite3.Row) -> bool:
    """The review bot's approval was ordered, or the order was sent and not confirmed. Of any head: GitHub keeps that
    verdict across new commits, and the cached head can lag the one approved."""
    return row["force_approved_oid"] is not None


def is_bot_status_overruled(config: Config, row: sqlite3.Row, head_oid: str | None, deadline: float) -> bool:
    """The review bot's red status does not stop the merge of the very commit the owner ordered its approval for,
    while every other check is green. Unread checks stay red."""
    from bridge.review_github import GitHubError, is_only_review_bot_status_red

    if not head_oid or not row["force_approved_url"] or row["force_approved_oid"] != head_oid:
        return False
    left = deadline - time.monotonic()
    try:
        return left >= MERGE_FACTS_MIN_S and is_only_review_bot_status_red(config, str(row["repo"]), head_oid, left)
    except GitHubError:
        return False


def is_approved_row(row: sqlite3.Row) -> bool:
    """A colleague's latest verdict is an approval, or the review bot approved and its latest review is of the head."""
    bot = bool(row["bot_cleared"]) and bool(row["bot_approved"])
    return bot or bool(json.loads(str(row["approved_by"] or "[]")))


def is_owner_reviewed_row(row: sqlite3.Row) -> bool:
    """The owner pressed Publish or recorded a decision, waived the approval, or pressed Merge for this head."""
    return row["reviewed_at"] is not None or row["approval_waived_at"] is not None or has_merge_ok_at_head(row)


def is_waiting_for_owner_review(config: Config, row: sqlite3.Row, base: str | None = None) -> bool:
    """The automatic merger waits for the owner's Publish, Merge press or waiver, as a lead's merge does, unless its
    repo's autonomy merge setting is alone. A backport, which gets no Publish, waits for it only where it is hold.
    `base`: the base just read from GitHub, as a PR retargeted since the poll is no longer what the queue read."""
    from bridge.backport import is_backport_base

    setting = config.autonomy_for("merge", str(row["repo"]))
    if setting == "alone" or is_owner_reviewed_row(row):
        return False
    return setting == "hold" or not is_backport_base(config.backport_bases, base or str(row["base"]))


def map_row_to_merge_facts(
    config: Config, row: sqlite3.Row, merge_block: str | None, waits_on: str | None = None
) -> MergeFacts:
    return MergeFacts(
        draft=bool(row["draft"]),
        approved=is_approved_row(row) or row["approval_waived_at"] is not None,
        checks=row["checks"],
        merge_state=row["merge_state"],
        merge_block=merge_block,
        held=row["held_at"] is not None,
        owner_reviewed=is_owner_reviewed_row(row),
        waits_on=waits_on,
        colleague_block=map_row_to_colleague_block(row),
        slack_question=row["slack_question"],
        merge_setting=config.autonomy_for("merge", str(row["repo"])),
    )


def map_row_to_colleague_block(row: sqlite3.Row, live: tuple[Sequence[str], Sequence[str]] | None = None) -> str | None:
    """From the queue's last read, or from `live` (threads, comments) just read from GitHub."""
    if live is not None:
        return map_logins_to_colleague_block(*live)
    # Read before this rule existed and not since: unknown. A new PR's are read in the poll that first sees it, and
    # until its threads are, the owner's rule waits on them.
    if (row["colleague_comments"] is None and row["comments_read_for"] is not None) or (
        row["colleague_threads"] is None and row["threads_read_for"] is not None
    ):
        return "the colleagues' comments are not read yet"
    return map_logins_to_colleague_block(
        json.loads(str(row["colleague_threads"] or "[]")), json.loads(str(row["colleague_comments"] or "[]"))
    )


def map_logins_to_colleague_block(threads: Sequence[str], comments: Sequence[str]) -> str | None:
    """What of the colleagues' is not processed yet, one login per thread or comment; None when nothing is. The owner
    asked that every colleague's comment be processed before a merge, an approval's or a nit's too."""
    parts: list[str] = []
    if threads:
        parts.append(f"{len(threads)} thread{'s' if len(threads) > 1 else ''} neither resolved nor answered")
    if comments:
        parts.append(f"{len(comments)} comment{'s' if len(comments) > 1 else ''} unanswered")
    return f"{', '.join(parts)} ({', '.join(sorted(set([*threads, *comments])))})" if parts else None


# Not a cycle's wait, which no order of merging ends.
_WAIT_FOR_PR_RE = re.compile(
    r"(?:stacked on|waits for|its body now says it merges after) ([^\s,]++)(?! to merge, which merges after this one)"
)


def map_row_to_dependency_blockers(
    row: sqlite3.Row,
    with_siblings: bool = True,
    live: Mapping[str, str] | None = None,
    merged_before: Collection[str] = (),
) -> list[str]:
    """Its waits on PRs outside its siblings, then, with_siblings, on the siblings it merges after. `live`: by ref, a
    body just read from GitHub. Its preconditions replace the queue's; a wait on a PR that quotes the queue's body
    holds while this body names that PR in any words, quoting it as it says it now; a PR it now says it merges after
    that the queue did not read is a wait until the next poll. A wait for a PR in `merged_before` is over: the same
    command merges that one first."""
    from bridge.review_deps import (
        PRECONDITION_PREFIX,
        find_sentence_naming,
        map_dependencies_to_quotes,
        map_markdown_to_dependencies,
        map_markdown_to_preconditions,
        map_sentence_to_quote,
    )

    outside: list[str] = json.loads(str(row["dep_blockers"] or "[]"))
    order: list[str] = json.loads(str(row["sibling_waits"] or "[]"))
    if live is not None and (body := live.get(str(row["ref"]))) is not None:
        repo, number = str(row["repo"]), int(row["number"])
        dependencies = map_markdown_to_dependencies(body, repo, number)
        said = map_dependencies_to_quotes(dependencies)
        quote = f" ({PRECONDITION_PREFIX}"

        def map_waits_to_live(waits: list[str]) -> list[str]:
            kept: list[str] = []
            for wait in waits:
                if wait.startswith(PRECONDITION_PREFIX):
                    continue
                head, quoted, _ = wait.partition(quote)
                if not quoted or not wait.startswith("waits for "):
                    kept.append(wait)
                elif sentence := said.get((pr := wait.split()[2]).casefold()) or find_sentence_naming(body, repo, pr):
                    kept.append(head + map_sentence_to_quote(sentence))
            return kept

        read = {ref.casefold() for ref in json.loads(str(row["must_merge"] or "[]"))}
        unread = [
            f"its body now says it merges after {ref}, which the queue has not read yet: wait for its next poll"
            f"{map_sentence_to_quote(sentence)}"
            for ref, sentence in dependencies
            if ref.casefold() not in read
        ]
        outside = [*map_markdown_to_preconditions(body, repo, number), *map_waits_to_live(outside), *unread]
        order = map_waits_to_live(order)
    return [
        wait
        for wait in ([*outside, *order] if with_siblings else outside)
        if not ((found := _WAIT_FOR_PR_RE.match(wait)) and found[1].lower() in merged_before)
    ]


def load_open_siblings(conn: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    """The open PRs this one merges together with. One whose body says it merges after this one, or one stacked on it
    however deep, is left out: it comes later anyway, so this one need not wait until it is ready too."""
    me = str(row["ref"]).removeprefix("pr:").casefold()
    siblings = conn.execute(
        "SELECT * FROM review_prs WHERE closed_at IS NULL AND ref IN (SELECT value FROM json_each(?)) ORDER BY ref",
        (str(row["siblings"] or "[]"),),
    ).fetchall()
    parents = {
        str(r["ref"]).casefold(): str(r["stack_parent"]).casefold()
        for r in conn.execute(
            "SELECT ref, stack_parent FROM review_prs WHERE closed_at IS NULL AND stack_parent IS NOT NULL"
        )
    }

    def is_stacked_on_me(ref: str) -> bool:
        seen: set[str] = set()
        while (ref := parents.get(ref, "")) and ref not in seen:
            if ref == str(row["ref"]).casefold():
                return True
            seen.add(ref)
        return False

    return [
        s
        for s in siblings
        if me not in {str(r).casefold() for r in json.loads(str(s["must_merge"] or "[]"))}
        and not is_stacked_on_me(str(s["ref"]).casefold())
    ]


def map_siblings_to_wait(
    row: sqlite3.Row, siblings: Sequence[sqlite3.Row], why_not: Callable[[sqlite3.Row], str | None]
) -> str | None:
    """The first sibling not ready on its own terms, which keeps the rest from merging without it, with the sentence
    that made them siblings."""
    quotes: dict[str, str] = json.loads(str(row["sibling_quotes"] or "{}"))
    for sibling in siblings:
        if (reason := why_not(sibling)) is not None:
            ref = str(sibling["ref"])
            return f"goes with {ref.removeprefix('pr:')}{quotes.get(ref, '')}, which is not ready: {reason}"
    return None


def find_dependency_wait(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    why_not: Callable[[sqlite3.Row], str | None] | None = None,
    siblings: Sequence[sqlite3.Row] | None = None,
    live: Mapping[str, str] | None = None,
    merged_before: Collection[str] = (),
) -> str | None:
    """The one dependency rule every merge path reads (the queue's Ready group and its lead's guard, the Merge button,
    the auto-merger): a PR its body names that must merge first and has not, or a sibling (a PR a body says it goes
    with) not ready by `why_not`, the caller's own rule; by default the lead's merge rule. Siblings are judged on the
    queue's last read, so a sibling that just turned ready lets the others through only after the next poll."""
    if blockers := map_row_to_dependency_blockers(row, live=live, merged_before=merged_before):
        return blockers[0]
    found = load_open_siblings(conn, row) if siblings is None else siblings
    # Judged as a PR of the same command, with its own waits on the stack excused.
    found = [s for s in found if str(s["ref"]).removeprefix("pr:").lower() not in merged_before]
    return map_siblings_to_wait(row, found, why_not or (lambda sibling: find_lead_wait_alone(config, sibling, live)))


def find_lead_wait_alone(config: Config, row: sqlite3.Row, live: Mapping[str, str] | None = None) -> str | None:
    """What keeps a PR from its lead's merge, its siblings aside."""
    if blockers := map_row_to_dependency_blockers(row, with_siblings=False, live=live):
        return blockers[0]
    waits = list_merge_waits(map_row_to_merge_facts(config, row, row["merge_block"]))
    # A backport whose diff check passed at this head needs no approval, as the guard's own check of it finds.
    if row["backport_waived"] and str(row["backport_key"] or "").startswith(f"{row['head_oid']} "):
        waits = tuple(w for w in waits if w != NOT_APPROVED)
    return ", ".join(waits) if waits else None


def load_merged_rows(conn: sqlite3.Connection, targets: list[Target]) -> dict[str, sqlite3.Row]:
    """The open queued PRs these merge targets name, by ref, and those handed over to a colleague."""
    rows: dict[str, sqlite3.Row] = {}
    for target in targets:
        if target.action != "gh pr merge":
            continue
        if target.key.startswith("pr:"):
            found = conn.execute(
                "SELECT * FROM review_prs WHERE lower(ref) = ? AND (closed_at IS NULL OR handed_over_at IS NOT NULL)",
                (target.key.lower(),),
            ).fetchall()
        else:
            repo, _, head = target.key.removeprefix("branch:").partition(":")
            found = conn.execute(
                "SELECT * FROM review_prs WHERE lower(repo) = ? AND head = ? "
                "AND (closed_at IS NULL OR handed_over_at IS NOT NULL)",
                (repo.lower(), head),
            ).fetchall()
        rows.update({str(r["ref"]): r for r in found})
    return rows


def find_merge_blocks(
    conn: sqlite3.Connection,
    config: Config,
    targets: list[Target],
    now: int,
    waived: list[str] | None = None,
    deadline: float | None = None,
) -> list[MergeRefusal]:
    """Merges the owner's rule forbids. A PR the queue's fresh cache finds ready passes on that; any other is read
    from GitHub once before it is refused, and a PR whose state cannot be read is refused. A merge not mapped to a
    queued PR passes: this guard only knows the owner's PRs. A backport (base in `backport_bases`) whose diff equals
    the merged default-branch PRs it names needs no approval; `waived` gets a line for each one that passes so."""
    from bridge.backport import check_backport, find_queued_backport_order_block, is_backport_base
    from bridge.review_github import GitHubError, fetch_merge_facts, fetch_pr_body

    deadline = deadline or time.monotonic() + MERGE_CHECK_BUDGET_S
    rows = load_merged_rows(conn, targets)
    if not rows:
        return []
    poll = conn.execute("SELECT ok_at FROM review_poll WHERE id = 1").fetchone()
    fresh = poll is not None and poll["ok_at"] is not None and now - int(poll["ok_at"]) <= GITHUB_STALE_S * 1000
    refusals = _find_unqueued_stack_prs(targets, rows)
    in_stack = {t.key: t for t in targets if t.lands_on is not None}
    # Beside a plain merge, which may name one of the stack's PRs and runs alone, no wait is excused.
    merging_nothing = {t.key for t in targets if t.action == NO_MERGE}
    has_plain_merge = any(
        t.action == "gh pr merge" and t.lands_on is None and t.key not in merging_nothing for t in targets
    )
    read_body = make_pr_reader(deadline, fetch_pr_body, BODY_READ_TIMEOUT_S)
    read_facts = make_pr_reader(
        deadline, lambda repo, number, left: fetch_merge_facts(config, repo, number, left), MERGE_FACTS_TIMEOUT_S
    )
    if len(rows) > 1:
        _read_ahead(config, [*rows.values()], fresh, read_body, read_facts)
    for ref, row in rows.items():
        if row["handed_over_at"] is not None:
            refusals.append(MergeRefusal(ref, (HANDED_OVER,), None, held_why=row["handed_over_to"]))
            continue
        # Only the owner's review or its lead ends a hold, so GitHub has nothing to confirm.
        if row["held_at"] is not None:
            refusals.append(MergeRefusal(ref, (HELD,), row["merge_block"], held_why=row["held_why"]))
            continue
        stacked = in_stack.get(ref.lower())
        merged_before = stacked.merged_before if stacked and not has_plain_merge else ()
        wait = find_live_dependency_wait(conn, config, row, read_body, merged_before)
        facts = map_row_to_merge_facts(config, row, row["merge_block"], wait)
        # A fresh cache may still be one poll behind a CI rerun or an approval, so a refusal is confirmed live first.
        cached_waits = list_merge_waits(facts) if fresh else ()
        head_oid: str | None = row["head_oid"]
        if not fresh or cached_waits:
            try:
                draft, approved, checks, merge_state, his, head_oid, threads, comments = read_facts(
                    str(row["repo"]), int(row["number"])
                )
            except GitHubError as exc:
                # A fresh cache's own reasons stand when GitHub can't confirm them.
                refusals.append(
                    MergeRefusal(
                        ref,
                        cached_waits,
                        facts.merge_block,
                        ci_blocked_by=find_ci_blocked_by(row, cached_waits, head_oid),
                        waits_on=facts.waits_on,
                        colleague_block=facts.colleague_block,
                        slack_question=facts.slack_question,
                    )
                    if cached_waits
                    else MergeRefusal(ref, (), row["merge_block"], str(exc))
                )
                continue
            block = map_live_threads_to_merge_block(row, his)
            # The owner's recorded waiver stands in for a GitHub approval; GitHub itself may not require one.
            facts = MergeFacts(
                draft,
                approved or row["approval_waived_at"] is not None,
                checks,
                merge_state,
                block,
                owner_reviewed=facts.owner_reviewed,
                waits_on=facts.waits_on,
                colleague_block=map_row_to_colleague_block(row, (threads, comments)),
                slack_question=facts.slack_question,
                merge_setting=facts.merge_setting,
            )
            if checks in _CI_RED_STATES and is_bot_status_overruled(config, row, head_oid, deadline):
                facts = replace(facts, checks="SUCCESS")
        waits = list_merge_waits(facts)
        if restricted := find_live_restricted_block(conn, config, row, read_body):
            waits = (*waits, restricted)
        is_backport = is_backport_base(config.backport_bases, str(row["base"]))
        lands_on = stacked.lands_on if stacked else None
        if config.backports_after_main and (is_backport or is_backport_base(config.backport_bases, lands_on or "")):
            repo, number = str(row["repo"]), int(row["number"])
            if early := find_queued_backport_order_block(conn, config, repo, number, deadline, lands_on):
                waits = (*waits, early)
        backport: str | None = None
        # A backport whose diff equals merged PRs carries their approval, never the owner's word on merging it.
        if NOT_APPROVED in waits and is_backport:
            verdict = check_backport(str(row["repo"]), int(row["number"]), config.backport_bases, deadline)
            if verdict is not None and verdict.waived:
                waits = tuple(w for w in waits if w != NOT_APPROVED)
                if not waits and waived is not None:
                    waived.append(f"bridge: {ref.removeprefix('pr:')} may merge: {verdict.reason}.")
            backport = verdict.reason if verdict is not None else None
        if waits:
            refusals.append(
                MergeRefusal(
                    ref,
                    waits,
                    facts.merge_block,
                    backport=backport,
                    ci_blocked_by=find_ci_blocked_by(row, waits, head_oid),
                    waits_on=facts.waits_on,
                    colleague_block=facts.colleague_block,
                    slack_question=facts.slack_question,
                )
            )
    return refusals


def _find_unqueued_stack_prs(targets: list[Target], rows: Mapping[str, sqlite3.Row]) -> list[MergeRefusal]:
    """The PRs a stack merge takes along unnamed that no check here knows, when others of that stack are queued. A
    stack with none queued passes, as a single merge outside the queue does."""
    queued = {ref.lower() for ref in rows}
    stacks: dict[str, list[str]] = {}
    for target in targets:
        if target.lands_on is not None:
            bottom = f"pr:{target.merged_before[0]}" if target.merged_before else target.key
            stacks.setdefault(bottom, []).append(target.key)
    return [
        MergeRefusal(key, (NOT_QUEUED,), None)
        for keys in stacks.values()
        if queued.intersection(keys)
        for key in keys
        if key not in queued
    ]


def _read_ahead(
    config: Config,
    rows: list[sqlite3.Row],
    fresh: bool,
    read_body: Callable[[str, int], object],
    read_facts: Callable[[str, int], object],
) -> None:
    """Reads together what the checks of several PRs will ask GitHub: one after another, a stack's do not fit the
    budget. The readers keep each answer or failure for the checks."""
    from concurrent.futures import ThreadPoolExecutor

    from bridge.restricted import list_touched, map_row_to_files
    from bridge.review_deps import PRECONDITION_PREFIX

    with ThreadPoolExecutor(READ_AHEAD_THREADS) as pool:
        for row in rows:
            if row["handed_over_at"] is not None or row["held_at"] is not None:
                continue
            pr = str(row["repo"]), int(row["number"])
            if not fresh or list_merge_waits(map_row_to_merge_facts(config, row, row["merge_block"])):
                pool.submit(read_facts, *pr)
            quoted = any(PRECONDITION_PREFIX in wait for wait in map_row_to_dependency_blockers(row))
            if quoted or list_touched(config, map_row_to_files(row)):
                pool.submit(read_body, *pr)


def make_pr_reader[T](
    deadline: float, fetch: Callable[[str, int, float], T], timeout_s: float
) -> Callable[[str, int], T]:
    """Reads a PR from GitHub once per merge check, its failure too: the dependency and restricted-path checks would
    otherwise read its body twice, and a second read that fails would refuse what the first one allowed."""
    from bridge.review_github import GitHubError

    read: dict[tuple[str, int], T | GitHubError] = {}

    def read_pr(repo: str, number: int) -> T:
        if (repo, number) not in read:
            try:
                left = deadline - time.monotonic()
                if left < MERGE_FACTS_MIN_S:
                    raise GitHubError("out of time before reading GitHub")
                read[repo, number] = fetch(repo, number, min(left, timeout_s))
            except GitHubError as exc:
                read[repo, number] = exc
        if isinstance(found := read[repo, number], GitHubError):
            raise found
        return found

    return read_pr


def find_live_restricted_block(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, read_body: Callable[[str, int], str]
) -> str | None:
    """A PR changing another team's code merges only with its why and the assistant's OK in its body, read now: the
    queue does not keep bodies. However it was opened, a host worker's included."""
    from bridge.restricted import find_pr_restricted_block, list_touched, map_row_to_files
    from bridge.review_github import GitHubError

    if not list_touched(config, map_row_to_files(row)):
        return None
    try:
        body = read_body(str(row["repo"]), int(row["number"]))
    except GitHubError as exc:
        return (
            f"it changes another team's code and its body, which must carry a why and an OK or an area waiver, could "
            f"not be read ({exc})"
        )
    block = find_pr_restricted_block(conn, config, row, body)
    return block.rstrip(".") if block else None


def find_live_dependency_wait(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    read_body: Callable[[str, int], str],
    merged_before: Collection[str] = (),
) -> str | None:
    """find_dependency_wait, but a wait on a sentence of a PR's body, its own or a sibling's, holds only if the body
    read from GitHub now still says it: the queue's copy has lagged an edit by minutes. A body that cannot be read
    keeps the queue's sentence, said to be as of its last poll."""
    from bridge.review_deps import PRECONDITION_PREFIX
    from bridge.review_github import GitHubError

    wait = find_dependency_wait(conn, config, row, merged_before=merged_before)
    # A quoted wait that `merged_before` ends may be out of date too: the body may now name another PR.
    excused = merged_before and any(PRECONDITION_PREFIX in w for w in map_row_to_dependency_blockers(row))
    if not excused and (wait is None or PRECONDITION_PREFIX not in wait):
        return wait
    siblings = load_open_siblings(conn, row)
    live: dict[str, str] = {}
    unread: list[str] = []
    for pr in (row, *siblings):
        # Its own waits come before any sibling's, so a sibling's body is read only when its own leave none.
        if pr is not row and map_row_to_dependency_blockers(row, live=live, merged_before=merged_before):
            break
        if not any(PRECONDITION_PREFIX in b for b in map_row_to_dependency_blockers(pr, with_siblings=pr is row)):
            continue
        repo, number = str(pr["repo"]), int(pr["number"])
        try:
            live[str(pr["ref"])] = read_body(repo, number)
        except GitHubError as exc:
            unread.append(f"{repo}#{number} ({exc})")
    wait = find_dependency_wait(conn, config, row, siblings=siblings, live=live, merged_before=merged_before)
    if wait is not None and PRECONDITION_PREFIX in wait and unread:
        return f"{wait}; the body text is as of the queue's last poll: reading {', '.join(unread)} live failed"
    if wait is None and excused and str(row["ref"]) not in live:
        return f"whether its body now names another PR it waits for is unknown: reading {', '.join(unread)} live failed"
    return wait


def map_live_threads_to_merge_block(row: sqlite3.Row, his_threads: int) -> str | None:
    """Threads are read live; an unanswered comment is known only from the queue's last read."""
    kept = [r for r in str(row["merge_block"] or "").split("; ") if r and "review thread" not in r]
    live = [f"{his_threads} review thread{'s are' if his_threads > 1 else ' is'} unresolved"] if his_threads else []
    return "; ".join([*live, *kept]) or None


def find_standing_rule_block(config: Config, row: sqlite3.Row, live: "LiveMergeFacts") -> MergeRefusal | None:
    """The guard's check under the owner's standing rule for merging by itself, on facts just read from GitHub: the
    owner's review (see is_waiting_for_owner_review), a colleague's approval (the review bot's alone or a waiver does
    not count), the review bot's review of the head without changes asked, GitHub's CLEAN, the head the queue read,
    and a base that is the default branch or a backport branch. None: it may merge."""
    from bridge.backport import is_backport_base

    ref = str(row["ref"])
    if row["held_at"] is not None:
        return MergeRefusal(ref, (HELD,), row["merge_block"], held_why=row["held_why"])
    block = map_live_threads_to_merge_block(row, live.his_threads)
    colleague = map_row_to_colleague_block(row, (live.colleague_threads, live.colleague_comments))
    facts = MergeFacts(
        live.draft,
        bool(live.approvers),
        live.checks,
        live.merge_state,
        block,
        owner_reviewed=not is_waiting_for_owner_review(config, row, live.base),
        colleague_block=colleague,
        slack_question=row["slack_question"],
    )
    waits = list(list_merge_waits(facts))
    if not live.bot_cleared:
        waits.append(f"{config.review_bot_name} has not reviewed the head without asking for changes")
    if live.merge_state != "CLEAN" and not {CONFLICTS, CONFLICTS_UNKNOWN, BLOCKED_ON_GITHUB} & set(waits):
        waits.append(f"GitHub's merge state is {live.merge_state or 'unknown'}, not CLEAN")
    if live.head_oid != row["head_oid"]:
        waits.append("new commits since the queue read it")
    base = live.base or ""
    if base != live.default_branch and not is_backport_base(config.backport_bases, base):
        waits.append(f"its base {base or '(unknown)'} is not the default branch")
    return (
        MergeRefusal(ref, tuple(waits), block, colleague_block=colleague, slack_question=row["slack_question"])
        if waits
        else None
    )


def find_ci_blocked_by(row: sqlite3.Row, waits: tuple[str, ...], head_oid: str | None) -> str | None:
    """The review queue's GitHub reason for red CI, when the queue read it at this head."""
    return row["ci_blocked_by"] if CI_RED in waits and head_oid and row["ci_blocked_for"] == head_oid else None


def map_merge_blocks_to_lines(refusals: list[MergeRefusal], owner: str, owner_at_start: str) -> list[str]:
    rule = (
        f"{owner_at_start}'s rule: a PR merges once {owner} published it or pressed Merge (or waived its approval; not "
        "needed where its repo's autonomy merge setting is alone) and it is approved on GitHub (a colleague or the "
        "review bot), CI is green or absent, it is not a draft and has no conflicts, no comment or thread of "
        f"{owner}'s is open, and every colleague's thread is resolved or answered and their comments answered (an "
        f"approval's text aside); settle {owner}'s comments first (fix or answer, and {owner} resolves the threads)."
    )
    prs_by_reason: dict[tuple[bool, str], list[str]] = {}
    for refusal in refusals:
        if refusal.error:
            reason = (
                f"cannot be checked for merging: GitHub could not be read ({refusal.error}), and the review queue's "
                f"copy is older than {GITHUB_STALE_S // 60} minutes. Retry once GitHub answers."
            )
        else:
            reasons = [map_wait_to_reason(wait, refusal, owner) for wait in refusal.waits]
            waived = (
                f" It needs no approval: {refusal.backport}."
                if refusal.backport and NOT_APPROVED not in refusal.waits
                else ""
            )
            reason = f"not mergeable yet: {'; '.join(reasons)}.{waived}"
        prs_by_reason.setdefault((refusal.error is not None, reason), []).append(refusal.ref.removeprefix("pr:"))
    lines = [
        f"bridge: {', '.join(prs)} {'' if is_unread else 'are ' if len(prs) > 1 else 'is '}{reason}"
        for (is_unread, reason), prs in prs_by_reason.items()
    ]
    # Said once: a stack may be refused for twenty PRs.
    return [f"{lines[0]} {rule}"] if len(lines) == 1 else [*lines, *([rule] if lines else [])]


def map_wait_to_reason(wait: str, refusal: MergeRefusal, owner: str) -> str:
    if wait == NOT_APPROVED and refusal.backport:
        return (
            f"not approved ({refusal.backport}; a backport skips approval only when its diff equals that of the "
            "merged default-branch PRs it names)"
        )
    if wait == OWNER_COMMENTS_OPEN:
        return f"{owner}'s comments are open ({refusal.merge_block})"
    if wait == COLLEAGUE_COMMENTS_OPEN:
        return (
            f"a colleague's comments are not processed: {refusal.colleague_block}; answer each on GitHub (a commit "
            "alone is no answer) or resolve its thread"
        )
    if wait == SLACK_QUESTION_OPEN:
        return f"{refusal.slack_question}; it can merge once they answer"
    if wait == NOT_OWNER_REVIEWED:
        return (
            f"it waits for {owner} to publish it or press Merge (or waive its approval); a colleague's or the bot's "
            "approval does not stand in"
        )
    if wait == WAITS_ON_PR and refusal.waits_on:
        return f"{refusal.waits_on} (the PRs its body names merge first, or together once all are ready)"
    if wait == CI_RED and refusal.ci_blocked_by:
        return f"{refusal.ci_blocked_by} (not a code failure; rerun the failed jobs once GitHub runs them again)"
    if wait == CONFLICTS_UNKNOWN:
        return "GitHub has not yet computed whether it conflicts with its base (merge state UNKNOWN); retry in a minute"
    if wait == NOT_QUEUED:
        return (
            f"not in {owner}'s review queue, so the stack merge would take it along unchecked (a new PR of ours is "
            "there after the next poll; a colleague's has to land on its own first)"
        )
    if wait == HANDED_OVER:
        return f"handed over to {refusal.held_why}, who merges it; undo: guild review take-back"
    if wait == HELD:
        return (
            f"held for {owner}'s review ({refusal.held_why}); the hold ends once {owner} comments or reviews on "
            "GitHub or publishes it after the hold, or its lead runs guild review unhold"
        )
    return wait


# Every write to a branch the guard reads: a push, a merge into it as another PR's base, a GitHub-side update.
_BRANCH_WRITES = frozenset(
    {"git push", "git push --delete", "git push --all", "gh pr merge (base branch)", "gh pr update-branch",
     "gh pr close --delete-branch", "gh api branch write"}
)  # fmt: skip


@dataclass(frozen=True)
class HeldWrite:
    ref: str
    head: str
    held_at: int
    held_by: str | None
    held_why: str | None
    action: str


def find_held_writes(conn: sqlite3.Connection, targets: list[Target]) -> list[HeldWrite]:
    """Writes to the head branch of a PR held for the owner's review: while they read it, its fixes stay local."""
    found: dict[str, HeldWrite] = {}
    for target in targets:
        for repo, branch in _map_target_to_written_branches(conn, target):
            # An empty branch is push --all: every branch of the repo.
            rows = conn.execute(
                """
                SELECT * FROM review_prs WHERE lower(repo) = ? AND (head = ? OR ? = '')
                  AND held_at IS NOT NULL AND closed_at IS NULL
                """,
                (repo.lower(), branch, branch),
            ).fetchall()
            for row in rows:
                found.setdefault(
                    str(row["ref"]),
                    HeldWrite(
                        str(row["ref"]), str(row["head"]), int(row["held_at"]), row["held_by"], row["held_why"],
                        target.action,
                    ),
                )  # fmt: skip
    return list(found.values())


def _map_target_to_written_branches(conn: sqlite3.Connection, target: Target) -> list[tuple[str, str]]:
    """The (repo, branch) pairs a target writes: a PR named by number writes its head, and its merge its base, read
    from the queue or else from the enrichment cache."""
    if target.action not in _BRANCH_WRITES and target.action != "gh pr merge":
        return []
    merge = target.action == "gh pr merge"
    if target.key.startswith("branch:"):
        repo, _, branch = target.key.removeprefix("branch:").partition(":")
        if not merge:
            return [(repo, branch)]
        rows = conn.execute(
            "SELECT base FROM review_prs WHERE lower(repo) = ? AND head = ? AND closed_at IS NULL",
            (repo.lower(), branch),
        ).fetchall()
        return [(repo, str(row["base"])) for row in rows]
    repo = target.key.removeprefix("pr:").split("#")[0]
    row = conn.execute(
        "SELECT head, base FROM review_prs WHERE lower(ref) = ? AND closed_at IS NULL", (target.key.lower(),)
    ).fetchone()
    if row is not None:
        return [(repo, str(row["base"] if merge else row["head"]))]
    cached = conn.execute(
        "SELECT data FROM enrichment WHERE lower(ref) = ? AND data IS NOT NULL", (target.key.lower(),)
    ).fetchone()
    branch = json.loads(cached["data"]).get("base" if merge else "head") if cached else None
    return [(repo, branch)] if isinstance(branch, str) and branch else []


def map_held_writes_to_lines(held: list[HeldWrite], owner: str, now: int) -> list[str]:
    lines: list[str] = []
    for write in held:
        pr = write.ref.removeprefix("pr:")
        by = f" by {write.held_by}" if write.held_by else ""
        why = f": {write.held_why}" if write.held_why else ""
        lines.append(
            f"bridge: {write.head} is the branch of {pr}, held for {owner}'s review{by} "
            f"{_convert_ms_to_age(now - write.held_at)} ago{why}. Nothing is pushed to it while {owner} reads it "
            f"({write.action} would change it). Keep the fix in a local commit or on a local branch, and push it once "
            f"the hold ends: when {owner} comments or reviews on GitHub or publishes it after the hold, or its lead "
            f"runs `guild review unhold {pr}`."
        )
    return lines


def _convert_ms_to_age(ms: int) -> str:
    minutes = max(0, ms) // 60_000
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h"
    return f"{minutes // 1440} d"


def _gh_pr_targets(
    action: str,
    args: list[str],
    env: list[str],
    cwd: str,
    read_repo: RepoReader,
    branch_override: str | None = None,
    branch_unknown: bool = False,
    dir_hidden: bool = False,
    value_options: frozenset[str] = _GH_MERGE_VALUE_OPTIONS,
    value_shorts: frozenset[str] = _GH_VALUE_SHORTS,
) -> tuple[list[Target], bool, bool]:
    """The PR a gh pr merge, close, ready or edit names; whether the shell or the environment may make it another
    one; and whether it was read from a checkout whose remote urls git config rewrites, as gh would see them."""
    repo: str | None = None
    positional: list[str] = []
    j = 0
    while j < len(args):
        arg = args[j]
        if arg in ("-R", "--repo") and j + 1 < len(args):
            repo = args[j + 1]
            j += 2
            continue
        if arg in value_options:
            j += 2
            continue
        letter, attached = read_short_cluster(arg, value_shorts)
        if letter is not None:
            j += 1 if attached is not None else 2
            continue
        if arg.startswith("--repo="):
            repo = arg.split("=", 1)[1]
        elif not arg.startswith("-"):
            positional.append(arg)
        j += 1
    verb = f"gh pr {action}"
    selector = positional[0] if positional else None
    if selector and not _is_expanded(selector) and (match := _PR_URL_RE.search(selector)):
        return [Target(f"pr:{match.group(1).lower()}#{match.group(2)}", verb)], False, False
    assigned = dict(w.split("=", 1) for w in env)
    if repo is None and "GH_REPO" in assigned:
        repo = assigned["GH_REPO"]
    from_checkout = repo is None
    unsure = (
        "GH_HOST" in assigned
        or (selector is not None and _is_expanded(selector))
        or (repo is not None and _is_expanded(repo))
        # Another git dir or config makes gh read another checkout's remotes.
        or (from_checkout and any(REPO_ENV_RE.match(w) for w in env))
        or ((from_checkout or not selector) and dir_hidden)
    )
    git = read_repo(cwd)
    rewritten = from_checkout and git is not None and git.custom_remote
    repo = (repo or (git.repo if git else None) or "").removeprefix("https://").removeprefix("github.com/").lower()
    if not repo:
        return [], unsure, rewritten
    if selector and selector.lstrip("#").isdigit():
        return [Target(f"pr:{repo}#{selector.lstrip('#')}", verb)], unsure, rewritten
    branch = selector or (None if branch_unknown else branch_override or (git.branch if git else None))
    return ([Target(f"branch:{repo}:{branch}", verb)] if branch else []), unsure, rewritten


def segment_command(
    command: str,
    heredoc_bodies: list[tuple[int, str]] | None = None,
    prefixes: list[list[str]] | None = None,
    expanding_bodies: list[tuple[int, str]] | None = None,
    redirections: list[list[str]] | None = None,
    substitutions: list[str] | None = None,
) -> list[tuple[list[str], str]]:
    """Simple commands, each with the operator that joined it to the previous one.

    Heredoc bodies are skipped; when heredoc_bodies is given, each body is appended to it with the index of
    the segment whose redirection opened it. Leading assignments and wrappers (env, command, ...) are dropped;
    when prefixes is given, each segment's dropped words are appended to it. expanding_bodies gets the bodies whose
    delimiter is unquoted, which the shell expands, substitutions included. When redirections is given, each
    segment's unquoted redirections (>f, 2>&1, < f, &>f) leave its words and are appended to it instead.
    substitutions gets the body of each $( ) and backtick pair inside double quotes and of each unquoted backtick
    pair: the shell runs them, while this lexer keeps them inside one word.

    A small shell lexer: quotes and backslashes are honoured, so a quoted or escaped `;` stays part of a
    word, adjacent quoted parts join into one word, and `#` starts a comment only at a word boundary.
    Unbalanced quotes return nothing: the shell would reject the command anyway.
    """
    segments: list[tuple[list[str], str]] = []
    words: list[str] = []
    word: list[str] = []
    in_word = False
    joined_by = ";"
    i = 0
    n = len(command)

    heredocs: list[tuple[str, bool, int, bool]] = []
    quoted_start = False
    # Any quoting in a heredoc's delimiter makes its body plain data; otherwise the shell expands it.
    word_quoted = False
    # How much of the word came before its first quoting: 2>"$LOG" is a redirection, '2>x' and 2\>x are not.
    unquoted_len = 0
    pending_operator: str | None = None
    redirected: list[str] = []
    target_pending = False
    # The word so far ends in an unquoted < or >, so a following & belongs to it (2>&1), not a new command.
    operator_end = False
    # Backticks pair across quotes: "`date "+%F"`" holds one substitution.
    open_tick = False
    # One $( with no closing ) means every later scan would also run to the end: scan no more.
    unbalanced = False

    def end_word() -> None:
        nonlocal in_word, quoted_start, pending_operator, word_quoted, target_pending
        if in_word:
            text = "".join(word)
            redirection = _REDIRECTION_RE.fullmatch(text)
            if redirection is not None and word_quoted and redirection.start(1) > unquoted_len:
                redirection = None
            if redirections is not None and (target_pending or (redirection and not text.startswith("<<"))):
                redirected.append(text)
                target_pending = not target_pending and redirection is not None and not redirection.group(1)
                word.clear()
                in_word = quoted_start = word_quoted = False
                return
            if pending_operator is not None:
                heredocs.append((text, pending_operator == "<<-", len(segments), word_quoted))
                pending_operator = None
            elif not quoted_start and text in ("<<", "<<-"):
                pending_operator = text
            elif not quoted_start and text.startswith("<<") and not text.startswith("<<<"):
                heredocs.append(
                    (
                        text.removeprefix("<<-") if text.startswith("<<-") else text[2:],
                        text.startswith("<<-"),
                        len(segments),
                        word_quoted,
                    )
                )
            words.append(text)
            word.clear()
            in_word = False
            quoted_start = False
            word_quoted = False

    def mark_quoted() -> None:
        nonlocal word_quoted, unquoted_len
        if not word_quoted:
            unquoted_len = sum(len(part) for part in word)
            word_quoted = True

    def end_segment(operator: str) -> None:
        nonlocal words, joined_by, redirected, target_pending
        end_word()
        stripped = strip_prefixes(words)
        if prefixes is not None:
            prefixes.append(words[: len(words) - len(stripped)])
        if redirections is not None:
            redirections.append(redirected)
        segments.append((stripped, joined_by))
        words, joined_by, redirected, target_pending = [], operator, [], False

    while i < n:
        ch = command[i]
        after_operator, operator_end = operator_end, False
        if ch == "$" and command.startswith("$'", i):
            # ANSI-C quoting: a backslash escapes the next character, \' included.
            quoted_start = quoted_start or not in_word
            mark_quoted()
            j = i + 2
            while j < n and command[j] != "'":
                if command[j] == "\\" and j + 1 < n:
                    word.append({"n": "\n", "t": "\t", "r": "\r"}.get(command[j + 1], command[j + 1]))
                    j += 2
                    continue
                word.append(command[j])
                j += 1
            if j >= n:
                return []
            in_word = True
            i = j + 1
        elif ch == "\\" and i + 1 < n:
            if command[i + 1] != "\n":
                mark_quoted()
                word.append(command[i + 1])
                in_word = True
            i += 2
        elif ch == "'":
            close = command.find("'", i + 1)
            if close < 0:
                return []
            quoted_start = quoted_start or not in_word
            mark_quoted()
            word.append(command[i + 1 : close])
            in_word = True
            i = close + 1
        elif ch == '"':
            quoted_start = quoted_start or not in_word
            mark_quoted()
            j = i + 1
            while j < n and command[j] != '"':
                if command.startswith("$(", j) and not unbalanced:
                    # A substitution's own quotes do not end the string: "$(kubectl -n "shop" get pods)".
                    end = find_substitution_end(command, j + 2)
                    if end >= 0:
                        if substitutions is not None:
                            substitutions.append(command[j + 2 : end])
                        word.append(command[j : end + 1])
                        j = end + 1
                        continue
                    unbalanced = True
                if command[j] == "`":
                    if not open_tick and substitutions is not None and (close := command.find("`", j + 1)) > 0:
                        substitutions.append(command[j + 1 : close])
                    open_tick = not open_tick
                if command[j] == "\\" and j + 1 < n and command[j + 1] in '"\\$`':
                    word.append(command[j + 1])
                    j += 2
                    continue
                word.append(command[j])
                j += 1
            if j >= n:
                return []
            in_word = True
            i = j + 1
        elif ch in " \t":
            end_word()
            i += 1
        elif ch == "#" and not in_word:
            newline = command.find("\n", i)
            i = n if newline < 0 else newline
        elif ch == "\n":
            end_segment("\n")
            i += 1
            # Heredoc bodies are data, not commands: skip to each delimiter line.
            while heredocs:
                delimiter, strip_tabs, owner, plain_data = heredocs.pop(0)
                body: list[str] = []
                while i < n:
                    newline = command.find("\n", i)
                    line = command[i:] if newline < 0 else command[i:newline]
                    i = n if newline < 0 else newline + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
                    body.append(line)
                if heredoc_bodies is not None:
                    heredoc_bodies.append((owner, "\n".join(body)))
                if expanding_bodies is not None and not plain_data:
                    expanding_bodies.append((owner, "\n".join(body)))
        elif ch == "&" and (after_operator or (not in_word and command.startswith("&>", i))):
            # Part of a redirection (2>&1, >&2, &>file), not a background job.
            word.append(ch)
            in_word = True
            i += 1
        elif command.startswith(("&&", "||", ";;", "|&"), i):
            end_segment(command[i : i + 2])
            i += 2
        elif ch in ";&|()":
            end_segment(ch)
            i += 1
        else:
            if ch == "`":
                if not open_tick and substitutions is not None and (close := command.find("`", i + 1)) > 0:
                    substitutions.append(command[i + 1 : close])
                open_tick = not open_tick
            word.append(ch)
            in_word = True
            operator_end = ch in "<>"
            i += 1
    end_segment(";")
    return segments


def find_substitution_end(command: str, at: int, depth: int = 0) -> int:
    """The index of the ) that closes a $( whose body starts at `at`, reading the quotes inside it; -1 if none."""
    n = len(command)
    open_parens = 1
    while at < n:
        ch = command[at]
        if ch == "\\":
            at += 2
            continue
        if ch == "'":
            close = command.find("'", at + 1)
            if close < 0:
                return -1
            at = close + 1
            continue
        if ch == '"':
            at += 1
            while at < n and command[at] != '"':
                if command.startswith("$(", at):
                    end = find_substitution_end(command, at + 2, depth + 1) if depth < 8 else -1
                    if end < 0:
                        return -1
                    at = end
                at += 2 if command[at] == "\\" else 1
            if at >= n:
                return -1
        elif ch == "(":
            open_parens += 1
        elif ch == ")":
            open_parens -= 1
            if not open_parens:
                return at
        at += 1
    return -1


def strip_prefixes(tokens: list[str]) -> list[str]:
    """Leading assignments and wrappers (env, /usr/bin/env, command, nice, timeout ...) with their options."""
    while tokens:
        name = PurePosixPath(tokens[0]).name
        if _ENV_ASSIGNMENT_RE.match(tokens[0]):
            tokens = tokens[1:]
        elif name in _WRAPPERS:
            tokens = _skip_wrapper_options(name, tokens[1:])
        elif name in ("timeout", "gtimeout") and (rest := _skip_timeout(tokens[1:])) is not None:
            tokens = rest
        else:
            break
    return tokens


def _skip_wrapper_options(wrapper: str, args: list[str]) -> list[str]:
    """The words after a wrapper's options (env -u NAME -i, nice -n 5); all its words when an option means no plain
    command follows, as env -S and command -v do."""
    value_option = _WRAPPER_VALUE_OPTIONS.get(wrapper)
    stop = _WRAPPER_STOPS.get(wrapper)
    at = 0
    while at < len(args) and args[at].startswith("-"):
        arg = args[at]
        if arg == "--":
            return args[at + 1 :]
        taken = value_option.match(arg) if value_option is not None else None
        if taken is not None:
            # -uNAME and --unset=NAME carry their value; -u NAME takes the next word.
            at += 1 if taken.end() < len(arg) else 2
            continue
        if stop is not None and stop.fullmatch(arg):
            return args
        at += 1
    return args[at:]


def _skip_timeout(args: list[str]) -> list[str] | None:
    """The command `timeout [options] DURATION` runs; None for a form not read, which then stays unread."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg in ("--foreground", "--preserve-status", "-v", "--verbose"):
            i += 1
        elif arg in ("-s", "-k", "--signal", "--kill-after"):
            i += 2
        elif arg.startswith(("-s", "-k", "--signal=", "--kill-after=")):
            i += 1
        else:
            return None
    if i >= len(args) or not _TIMEOUT_DURATION_RE.fullmatch(args[i]) or i + 1 >= len(args):
        return None
    return args[i + 1 :]


def _has_inner_parent(path: str) -> bool:
    """A .. after a name: git -C takes it after a symlink, physically, and ~user/.. names no directory we know."""
    parts = path.split("/")
    while parts and parts[0] == "..":
        parts.pop(0)
    return ".." in parts


def list_input_files(redirections: list[str]) -> list[str]:
    """The files a command's input redirections read: <f, < f, 0<f, never a heredoc."""
    files = [_INPUT_REDIRECTION_RE.sub("", r, count=1) for r in redirections if _INPUT_REDIRECTION_RE.match(r)]
    files += [after for sign, after in pairwise(redirections) if _INPUT_REDIRECTION_RE.fullmatch(sign)]
    return [f for f in files if f]


_INPUT_REDIRECTION_RE = re.compile(r"\d*<(?![<>&])")


def list_commands_with_directory(
    command: str, cwd: str | None, home: str | None = None, prefixes: list[list[str]] | None = None
) -> list[tuple[list[str], str | None, list[str]]]:
    """Each simple command with the directory it runs in, following cd, and its redirections; the directory is None
    after a cd to a path the shell builds. With home, paths are a worker host's, as in _resolve. prefixes gets each
    found command's dropped assignments and wrappers."""
    found: list[tuple[list[str], str | None, list[str]]] = []
    redirections: list[list[str]] = []
    dropped: list[list[str]] = []
    directory: str | None = cwd
    segments = segment_command(command, prefixes=dropped, redirections=redirections)
    # Unbalanced quotes give no segments but leave the ones read so far in the other lists.
    if not segments:
        return []
    for (tokens, _), redirected, words_dropped in zip(segments, redirections, dropped, strict=True):
        while tokens and tokens[0] in SHELL_KEYWORDS:
            tokens = tokens[1:]
        if tokens[:1] == ["cd"]:
            operands = list(dropwhile(lambda w: w.startswith("-") and w != "-", tokens[1:]))
            destination = _expand_home_variable(operands[0] if operands else "~")
            hidden = destination == "-" or any(c in destination for c in "$`")
            directory = None if directory is None or hidden else _resolve(directory, destination, home)
            continue
        found.append((tokens, directory, redirected))
        if prefixes is not None:
            prefixes.append(words_dropped)
    return found


def is_path_under(directory: str | None, path: str, roots: Sequence[str], home: str | None = None) -> bool:
    """Whether path, read in directory, is one of roots or inside one; ~ and $HOME count in both. With no directory
    only a path from / or ~ is read."""
    path = _expand_home_variable(path)
    if directory is None and not path.startswith(("/", "~")):
        return False
    resolved_roots = tuple(_resolve("/", _expand_home_variable(r), home) for r in roots)
    return _is_under(_resolve(directory or "/", path, home), resolved_roots)


def _expand_home_variable(path: str) -> str:
    """$HOME or ${HOME} at the start of a path as ~, which _resolve reads."""
    for variable in ("$HOME", "${HOME}"):
        if path == variable or path.startswith(variable + "/"):
            return "~" + path[len(variable) :]
    return path


def _resolve(base: str, path: str, host_home: str | None = None) -> str:
    """With host_home, a path on a worker host: its ~ is the host's, and ~user stays literal, so nothing is read."""
    if host_home is None:
        return os.path.normpath(os.path.join(base, os.path.expanduser(path)))
    if path == "~" or path.startswith("~/"):
        path = host_home + path[1:]
    return os.path.normpath(os.path.join(base, path))
